"""Offline capture export: turn a SocketCAN candump log into CSV or JSONL rows for plotting and diffing.

The exporter decodes through the same reader the diagnoser and replayer use, so an exported row always
agrees with the numbers those tools report for the same capture.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .candump_diag import CaptureParseError, decode_event_entry, iter_capture_records

CSV_COLUMNS: Tuple[str, ...] = (
    "t_ms",
    "kind",
    "iface",
    "node_id",
    "finger_index",
    "angle_deg",
    "target_angle_deg",
    "current_ma",
    "current_cap_ma",
    "temp_c",
    "seq",
)

EXPORT_FORMATS = ("csv", "jsonl")


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _row(entry: Dict[str, Any]) -> List[str]:
    return [
        _csv_cell(entry.get("t_ms")),
        _csv_cell(entry["kind"]),
        _csv_cell(entry["iface"]),
        _csv_cell(entry["node_id"]),
        _csv_cell(entry["finger_index"]),
        _csv_cell(entry.get("angle_deg")),
        _csv_cell(entry.get("target_angle_deg")),
        _csv_cell(entry.get("current_ma")),
        _csv_cell(entry.get("max_current_ma")),
        _csv_cell(entry.get("temp_c")),
        _csv_cell(entry["seq"]),
    ]


def decode_capture(lines: Sequence[str]) -> Tuple[List[Dict[str, Any]], int, int]:
    """Decode a capture into timeline entries (t_ms relative to the first parsed frame).

    Returns (entries, skipped_lines, undecodable_frames). `skipped_lines` counts candump lines that are
    not valid frames at all; `undecodable_frames` counts valid CAN frames that are not decodable hand
    frames (bad CRC, foreign arbitration ID) so neither silently disappears from the row count.
    """
    entries: List[Dict[str, Any]] = []
    skipped_lines = 0
    undecodable = 0
    t_origin: Optional[float] = None
    for record in iter_capture_records(lines):
        if isinstance(record, CaptureParseError):
            skipped_lines += 1
            continue
        if t_origin is None:
            t_origin = record.ts
        entry = decode_event_entry(record, t_origin=t_origin, include_commands=True)
        if entry is None:
            undecodable += 1
            continue
        entries.append(entry)
    return entries, skipped_lines, undecodable


def render_csv(entries: Sequence[Dict[str, Any]], *, source: str = "", skipped_lines: int = 0, undecodable_frames: int = 0) -> str:
    """Render decoded entries as comment-headed CSV (LF line endings, quoted only where required)."""
    buf = io.StringIO()
    buf.write("# dexhand-can-protocol-tools capture export (CSV)\n")
    if source:
        buf.write(f"# source: {source}\n")
    buf.write(f"# rows: {len(entries)}  skipped_lines: {skipped_lines}  undecodable_frames: {undecodable_frames}\n")
    buf.write("# columns: " + ",".join(CSV_COLUMNS) + "\n")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for entry in entries:
        writer.writerow(_row(entry))
    return buf.getvalue()


def render_jsonl(entries: Sequence[Dict[str, Any]]) -> str:
    """Render decoded entries as one compact JSON object per line."""
    return "".join(
        json.dumps(entry, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n" for entry in entries
    )


def export_capture(lines: Sequence[str], *, fmt: str = "csv", source: str = "") -> Tuple[str, Dict[str, Any]]:
    """Decode a capture and render it. Returns (payload_text, summary)."""
    kind = (fmt or "").strip().lower()
    if kind not in EXPORT_FORMATS:
        raise ValueError(f"Unknown export format {fmt!r}; expected one of {list(EXPORT_FORMATS)}")
    entries, skipped_lines, undecodable = decode_capture(lines)
    if kind == "csv":
        text = render_csv(entries, source=source, skipped_lines=skipped_lines, undecodable_frames=undecodable)
    else:
        text = render_jsonl(entries)
    summary = {
        "schema": "guma_dexhand_can_export/1.0.0",
        "format": kind,
        "rows": len(entries),
        "telemetry_rows": sum(1 for e in entries if e["kind"] == "telemetry"),
        "command_rows": sum(1 for e in entries if e["kind"] == "command"),
        "skipped_lines": skipped_lines,
        "undecodable_frames": undecodable,
    }
    return text, summary
