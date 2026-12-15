"""Offline SocketCAN candump parser, timeline replayer, and heartbeat/drop/over-temp/over-current diagnoser.

The capture reader is shared by the diagnoser, the replayer and the CSV/JSONL exporter so that line
numbers, interface names, timestamps and decoded fields are computed exactly once per capture.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from .protocol import (
    CMD_BASE_CAN_ID,
    TELEMETRY_BASE_CAN_ID,
    CanFrame,
    decode_finger_command,
    decode_hand_telemetry,
)

CANDUMP_LINE_RE = re.compile(
    r"^\s*\((\d+(?:\.\d+)?)\)\s+([A-Za-z0-9_.:-]+)\s+([0-9A-Fa-f]{3}|[0-9A-Fa-f]{8})#([0-9A-Fa-f]{0,16})\s*$"
)

FINGERS_PER_NODE = 6  # one telemetry frame per finger; the node cycles all six channels round-robin
DIAG_SCHEMA = "guma_dexhand_can_diag/1.1.0"
REPLAY_SCHEMA = "guma_dexhand_can_replay/2.1.0"


def _require_pos_finite(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite positive number, got {val!r}")
    try:
        f = float(val)
    except (OverflowError, ValueError, TypeError) as exc:
        raise ValueError(f"{name} must be a finite positive number, got {val!r}") from exc
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {val!r}")
    return f


def parse_candump_line(line: str) -> Tuple[float, str, CanFrame]:
    m = CANDUMP_LINE_RE.match(line)
    if not m:
        raise ValueError("Line does not match SocketCAN candump format '(ts) iface ID#HEX'")
    ts = float(m.group(1))
    if not math.isfinite(ts):
        raise ValueError("Non-finite timestamp in candump line")
    iface = m.group(2)
    id_hex = m.group(3)
    data_hex = m.group(4)
    if len(data_hex) % 2 != 0:
        raise ValueError("Odd-length hex payload in candump line")
    frame = CanFrame(
        arbitration_id=int(id_hex, 16),
        data=bytes.fromhex(data_hex),
        is_extended_id=(len(id_hex) == 8),
    )
    return ts, iface, frame


@dataclass(frozen=True)
class CaptureEvent:
    """One successfully parsed candump line."""

    lineno: int
    ts: float
    iface: str
    frame: CanFrame


@dataclass(frozen=True)
class CaptureParseError:
    """One candump line that could not be parsed (kept with its 1-based line number and reason)."""

    lineno: int
    reason: str


CaptureRecord = Union[CaptureEvent, CaptureParseError]


def iter_capture_records(lines: Sequence[str]) -> Iterator[CaptureRecord]:
    """Yield one record per non-comment candump line: a CaptureEvent, or a CaptureParseError for a bad line.

    Blank lines and '#' comments are skipped without producing a record. Non-string entries in the
    sequence produce a CaptureParseError so a caller-supplied list of parsed lines cannot smuggle a
    non-str through.
    """
    if not isinstance(lines, (list, tuple)):
        raise ValueError("lines must be a sequence of strings")
    for lineno, raw in enumerate(lines, 1):
        if not isinstance(raw, str):
            yield CaptureParseError(lineno, "Non-string entry in candump input")
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            ts, iface, frame = parse_candump_line(stripped)
        except ValueError as exc:
            yield CaptureParseError(lineno, str(exc))
            continue
        yield CaptureEvent(lineno=lineno, ts=ts, iface=iface, frame=frame)


def is_telemetry_frame(frame: CanFrame) -> bool:
    return (not frame.is_extended_id) and (TELEMETRY_BASE_CAN_ID <= frame.arbitration_id <= TELEMETRY_BASE_CAN_ID + 15)


def is_command_frame(frame: CanFrame) -> bool:
    return (not frame.is_extended_id) and (CMD_BASE_CAN_ID <= frame.arbitration_id <= CMD_BASE_CAN_ID + 15)


def decode_event_entry(event: CaptureEvent, *, t_origin: Optional[float] = None, include_commands: bool = True) -> Optional[Dict[str, Any]]:
    """Decode a capture event into a timeline/report entry, or None for a non-hand/undecodable frame.

    Telemetry entries carry the measured channel state, command entries carry the requested target and
    current cap. `t_ms` is relative to `t_origin` (the capture's first parsed frame) when given.
    """
    frame = event.frame
    t_ms = None if t_origin is None else round((event.ts - t_origin) * 1000.0, 2)
    if is_telemetry_frame(frame):
        try:
            tel = decode_hand_telemetry(frame)
        except ValueError:
            return None
        return {
            "line": event.lineno,
            "kind": "telemetry",
            "t_ms": t_ms,
            "iface": event.iface,
            "node_id": tel.node_id,
            "finger_index": tel.finger_index,
            "angle_deg": round(tel.position_mdeg / 1000.0, 2),
            "current_ma": tel.current_ma,
            "temp_c": tel.temp_c,
            "seq": tel.seq,
        }
    if include_commands and is_command_frame(frame):
        try:
            cmd = decode_finger_command(frame)
        except ValueError:
            return None
        return {
            "line": event.lineno,
            "kind": "command",
            "t_ms": t_ms,
            "iface": event.iface,
            "node_id": cmd.node_id,
            "finger_index": cmd.finger_index,
            "target_angle_deg": round(cmd.target_pos_mdeg / 1000.0, 2),
            "max_current_ma": cmd.max_current_ma,
            "seq": cmd.seq,
        }
    return None


def iter_capture_entries(lines: Sequence[str], *, include_commands: bool = True) -> Iterator[Dict[str, Any]]:
    """Yield decoded hand frames from a capture with `t_ms` relative to the first parsed frame."""
    t_origin: Optional[float] = None
    for record in iter_capture_records(lines):
        if not isinstance(record, CaptureEvent):
            continue
        if t_origin is None:
            t_origin = record.ts
        entry = decode_event_entry(record, t_origin=t_origin, include_commands=include_commands)
        if entry is not None:
            yield entry


def diagnose_candump_lines(
    lines: Sequence[str],
    max_heartbeat_gap_ms: float = 100.0,
    max_temp_c: float = 75.0,
    max_current_ma: float = 2500.0,
    *,
    check_seq_drops: bool = False,
    check_command_frames: bool = False,
    check_finger_stalls: bool = False,
    max_finger_gap_ms: Optional[float] = None,
) -> Dict[str, Any]:
    """Audit offline SocketCAN candump lines for CRC, heartbeat timeout, sequence gaps, over-temp, and over-current.

    `max_heartbeat_gap_ms` guards a whole node (0x300+node): any silence longer than it is a node outage.
    `check_finger_stalls` additionally guards each finger channel on its own, which is what catches a
    single dead sensor on a hand that keeps reporting the other five. Its window defaults to
    `max_heartbeat_gap_ms * FINGERS_PER_NODE` so a healthy round-robin node is never flagged; a channel
    that stops updating inside the capture (`FINGER_HEARTBEAT_GAP`) or that is already silent when the
    capture ends (`FINGER_SILENT_AT_END`) is reported.
    """
    gap_ms_cap = _require_pos_finite(max_heartbeat_gap_ms, "max_heartbeat_gap_ms")
    temp_cap = _require_pos_finite(max_temp_c, "max_temp_c")
    cur_cap = _require_pos_finite(max_current_ma, "max_current_ma")
    if not isinstance(check_finger_stalls, bool):
        raise ValueError("check_finger_stalls must be a strict boolean")
    if max_finger_gap_ms is not None and not check_finger_stalls:
        raise ValueError("max_finger_gap_ms requires check_finger_stalls=True")
    finger_gap_cap = gap_ms_cap * FINGERS_PER_NODE
    if max_finger_gap_ms is not None:
        finger_gap_cap = _require_pos_finite(max_finger_gap_ms, "max_finger_gap_ms")

    faults: List[Dict[str, Any]] = []
    parsed_frames = 0
    telemetry_frames = 0
    dropped_frames = 0
    # Key per (iface, node_id) so independent interfaces reusing a node ID never collide
    last_ts_by_stream: Dict[Tuple[str, int], float] = {}
    last_seq_by_stream: Dict[Tuple[str, int], int] = {}
    peak_temp_c = -999
    peak_current_ma = 0
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None

    # Key per (iface, node_id, finger_index): the channel heartbeat view the live backends already keep
    streams: Dict[Tuple[str, int, int], Dict[str, Any]] = {}

    def _stream(iface: str, node_id: int, finger_index: int, ts: float) -> Dict[str, Any]:
        key = (iface, node_id, finger_index)
        st = streams.get(key)
        if st is None:
            st = {
                "iface": iface,
                "node_id": node_id,
                "finger_index": finger_index,
                "frames": 0,
                "first_ts": ts,
                "last_ts": ts,
                "max_gap_ms": 0.0,
                "last_angle_deg": 0.0,
                "last_current_ma": 0,
                "last_temp_c": 0,
                "last_seq": 0,
                "peak_temp_c": -999,
                "peak_current_ma": 0,
            }
            streams[key] = st
        return st

    for record in iter_capture_records(lines):
        if isinstance(record, CaptureParseError):
            code = "MALFORMED_LINE" if record.reason == "Non-string entry in candump input" else "MALFORMED_FRAME"
            faults.append({"line": record.lineno, "code": code, "detail": record.reason})
            continue
        ts = record.ts
        iface = record.iface
        frame = record.frame
        parsed_frames += 1
        if first_ts is None:
            first_ts = ts
        last_ts = ts

        if is_telemetry_frame(frame):
            try:
                tel = decode_hand_telemetry(frame)
            except ValueError as exc:
                faults.append({"line": record.lineno, "code": "CRC_OR_DECODE_FAULT", "detail": str(exc)})
                continue
            telemetry_frames += 1
            peak_temp_c = max(peak_temp_c, tel.temp_c)
            peak_current_ma = max(peak_current_ma, tel.current_ma)

            st = _stream(iface, tel.node_id, tel.finger_index, ts)
            finger_gap_ms = (ts - st["last_ts"]) * 1000.0
            if st["frames"] > 0:
                st["max_gap_ms"] = max(st["max_gap_ms"], finger_gap_ms)
            st["frames"] += 1
            st["last_ts"] = ts
            st["last_angle_deg"] = round(tel.position_mdeg / 1000.0, 2)
            st["last_current_ma"] = tel.current_ma
            st["last_temp_c"] = tel.temp_c
            st["last_seq"] = tel.seq
            st["peak_temp_c"] = max(st["peak_temp_c"], tel.temp_c)
            st["peak_current_ma"] = max(st["peak_current_ma"], tel.current_ma)

            stream_key = (iface, tel.node_id)
            prev_ts = last_ts_by_stream.get(stream_key)
            node_silent = False
            if prev_ts is not None:
                gap_ms = (ts - prev_ts) * 1000.0
                if gap_ms < 0.0:
                    faults.append({"line": record.lineno, "code": "NON_MONOTONIC_TS", "detail": f"{iface}/node {tel.node_id} timestamp went backwards ({gap_ms:.2f} ms)"})
                elif gap_ms > gap_ms_cap:
                    node_silent = True
                    faults.append({"line": record.lineno, "code": "HEARTBEAT_GAP", "detail": f"{iface}/node {tel.node_id} gap {gap_ms:.1f} ms exceeds {gap_ms_cap:.1f} ms"})
            last_ts_by_stream[stream_key] = ts

            # A channel stall only counts when the node itself kept reporting: node-wide silence is the
            # HEARTBEAT_GAP above, reporting both for one gap would double-count the same outage.
            if check_finger_stalls and not node_silent and finger_gap_ms > finger_gap_cap:
                faults.append(
                    {
                        "line": record.lineno,
                        "code": "FINGER_HEARTBEAT_GAP",
                        "detail": f"{iface}/node {tel.node_id} finger {tel.finger_index} channel silent {finger_gap_ms:.1f} ms (cap {finger_gap_cap:.1f} ms) while the node kept reporting",
                    }
                )

            prev_seq = last_seq_by_stream.get(stream_key)
            if prev_seq is not None and check_seq_drops:
                delta = (tel.seq - prev_seq) & 0xFF
                if delta == 0:
                    faults.append({"line": record.lineno, "code": "DUPLICATE_SEQ", "detail": f"{iface}/node {tel.node_id} repeated seq={tel.seq}"})
                elif delta >= 128:
                    faults.append(
                        {
                            "line": record.lineno,
                            "code": "OUT_OF_ORDER_OR_RESET_SEQ",
                            "detail": f"{iface}/node {tel.node_id} uint8 sequence stepped backwards {prev_seq}->{tel.seq} (reorder or reset)",
                        }
                    )
                elif delta > 1:
                    missed = delta - 1
                    dropped_frames += missed
                    faults.append(
                        {
                            "line": record.lineno,
                            "code": "DROPPED_FRAME_SEQ_GAP",
                            "detail": f"{iface}/node {tel.node_id} uint8 sequence jumped {prev_seq}->{tel.seq} ({missed} missed)",
                        }
                    )
            last_seq_by_stream[stream_key] = tel.seq

            if tel.temp_c >= temp_cap:
                faults.append({"line": record.lineno, "code": "OVER_TEMP", "detail": f"{iface}/node {tel.node_id} finger {tel.finger_index} temp {tel.temp_c} C >= {temp_cap:.1f} C"})
            if tel.current_ma >= cur_cap:
                faults.append({"line": record.lineno, "code": "OVER_CURRENT", "detail": f"{iface}/node {tel.node_id} finger {tel.finger_index} current {tel.current_ma} mA >= {cur_cap:.1f} mA"})
        elif check_command_frames and is_command_frame(frame):
            try:
                decode_finger_command(frame)
            except ValueError as exc:
                faults.append({"line": record.lineno, "code": "COMMAND_CRC_OR_DECODE_FAULT", "detail": str(exc)})

    if check_finger_stalls and last_ts is not None:
        for st in streams.values():
            silent_ms = (last_ts - st["last_ts"]) * 1000.0
            if silent_ms > finger_gap_cap:
                faults.append(
                    {
                        "line": 0,
                        "code": "FINGER_SILENT_AT_END",
                        "detail": f"{st['iface']}/node {st['node_id']} finger {st['finger_index']} last report {silent_ms:.1f} ms before the end of the capture (cap {finger_gap_cap:.1f} ms)",
                    }
                )

    if parsed_frames == 0:
        faults.append({"line": 0, "code": "EMPTY_CAPTURE", "detail": "No valid CAN frames found in capture"})
    elif telemetry_frames == 0:
        faults.append({"line": 0, "code": "NO_TELEMETRY_FRAMES", "detail": "Capture contained valid CAN frames but zero hand telemetry frames (0x300..0x30F)"})

    fault_code_counts: Dict[str, int] = {}
    for f in faults:
        fault_code_counts[f["code"]] = fault_code_counts.get(f["code"], 0) + 1

    capture_duration_ms = (
        round((last_ts - first_ts) * 1000.0, 2)
        if (first_ts is not None and last_ts is not None and last_ts >= first_ts)
        else 0.0
    )
    stream_list = [
        {
            "iface": st["iface"],
            "node_id": st["node_id"],
            "finger_index": st["finger_index"],
            "frames": st["frames"],
            "first_ms": round((st["first_ts"] - first_ts) * 1000.0, 2) if first_ts is not None else 0.0,
            "last_ms": round((st["last_ts"] - first_ts) * 1000.0, 2) if first_ts is not None else 0.0,
            "max_gap_ms": round(st["max_gap_ms"], 2),
            "last_angle_deg": st["last_angle_deg"],
            "last_current_ma": st["last_current_ma"],
            "last_temp_c": st["last_temp_c"],
            "last_seq": st["last_seq"],
            "peak_temp_c": st["peak_temp_c"],
            "peak_current_ma": st["peak_current_ma"],
        }
        for st in sorted(streams.values(), key=lambda s: (s["iface"], s["node_id"], s["finger_index"]))
    ]

    return {
        "schema": DIAG_SCHEMA,
        "passed": len(faults) == 0,
        "parsed_frames": parsed_frames,
        "telemetry_frames": telemetry_frames,
        "dropped_frames": dropped_frames,
        "peak_temp_c": peak_temp_c if telemetry_frames > 0 else None,
        "peak_current_ma": peak_current_ma if telemetry_frames > 0 else None,
        "capture_duration_ms": capture_duration_ms,
        "stream_count": len(stream_list),
        "finger_gap_cap_ms": round(finger_gap_cap, 2) if check_finger_stalls else None,
        "fault_count": len(faults),
        "fault_code_counts": fault_code_counts,
        "faults": faults,
        "streams": stream_list,
    }


def replay_candump_lines(
    lines: Sequence[str],
    *,
    max_heartbeat_gap_ms: float = 100.0,
    max_temp_c: float = 75.0,
    max_current_ma: float = 2500.0,
    check_finger_stalls: bool = True,
    max_finger_gap_ms: Optional[float] = None,
    max_events: Optional[int] = None,
) -> Dict[str, Any]:
    """Decode and reconstruct a per-(iface, node, finger) trajectory, command stream, and drop/fault diagnostic summary.

    `max_events` caps the returned timeline (default: every decoded event). The report always says how
    many events were decoded, how many were returned, and whether the timeline was cut, so a truncated
    report can never be mistaken for a complete capture.
    """
    if max_events is not None:
        if isinstance(max_events, bool) or not isinstance(max_events, int):
            raise ValueError(f"max_events must be an integer or None, got {max_events!r}")
        if max_events < 1:
            raise ValueError(f"max_events must be >= 1 (use None for the full timeline), got {max_events}")

    diag = diagnose_candump_lines(
        lines,
        max_heartbeat_gap_ms=max_heartbeat_gap_ms,
        max_temp_c=max_temp_c,
        max_current_ma=max_current_ma,
        check_seq_drops=True,
        check_command_frames=True,
        check_finger_stalls=check_finger_stalls,
        max_finger_gap_ms=max_finger_gap_ms,
    )

    timeline: List[Dict[str, Any]] = []
    finger_latest: Dict[str, Dict[str, Any]] = {}
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None

    for record in iter_capture_records(lines):
        if not isinstance(record, CaptureEvent):
            continue
        if first_ts is None:
            first_ts = record.ts
        last_ts = record.ts
        entry = decode_event_entry(record, t_origin=first_ts, include_commands=True)
        if entry is None:
            continue
        timeline.append(entry)
        if entry["kind"] == "telemetry":
            finger_latest[f"{entry['iface']}:node{entry['node_id']}:f{entry['finger_index']}"] = entry

    events_decoded = len(timeline)
    events_returned = events_decoded if max_events is None else min(events_decoded, max_events)
    duration_ms = round(((last_ts - first_ts) * 1000.0), 2) if (first_ts is not None and last_ts is not None and last_ts >= first_ts) else 0.0
    return {
        "schema": REPLAY_SCHEMA,
        "passed": diag["passed"],
        "duration_ms": duration_ms,
        "events_decoded": events_decoded,
        "events_returned": events_returned,
        "events_omitted": events_decoded - events_returned,
        "timeline_truncated": events_returned < events_decoded,
        "diagnostics": diag,
        "final_finger_state": dict(sorted(finger_latest.items())),
        "timeline": timeline[:events_returned],
    }
