"""Capture-audit and export tests: per-finger channel stalls, honest replay truncation, CSV/JSONL export."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dexhand_can_tools.candump_diag import diagnose_candump_lines, replay_candump_lines
from dexhand_can_tools.cli import main as cli_main
from dexhand_can_tools.export import CSV_COLUMNS, decode_capture, export_capture, render_csv, render_jsonl
from dexhand_can_tools.protocol import (
    CanFrame,
    FingerCommand,
    HandTelemetry,
    encode_finger_command,
    encode_hand_telemetry,
)

DUMP_PATH = Path(__file__).resolve().parents[1] / "examples" / "synthetic_hand_candump.log"


def _tel_line(
    ts: float,
    finger: int,
    *,
    node: int = 1,
    iface: str = "vcan0",
    pos_mdeg: int = 10000,
    cur_ma: int = 400,
    temp_c: int = 38,
    seq: int = 0,
) -> str:
    frame = encode_hand_telemetry(HandTelemetry(node, finger, pos_mdeg, cur_ma, temp_c, seq))
    return f"({ts:.6f}) {iface} {frame.to_candump_payload()}"


def _cmd_line(ts: float, finger: int, *, node: int = 1, iface: str = "vcan0", target_mdeg: int = 30000, seq: int = 1) -> str:
    frame = encode_finger_command(FingerCommand(node, finger, target_mdeg, 1200, seq))
    return f"({ts:.6f}) {iface} {frame.to_candump_payload()}"


def _round_robin(
    duration_s: float = 1.0,
    step_s: float = 0.02,
    *,
    silent_finger: int | None = None,
    silent_from_s: float | None = None,
    silent_until_s: float | None = None,
) -> list[str]:
    """Round-robin telemetry capture: one frame per finger per cycle, node sequence incrementing per frame."""
    lines: list[str] = []
    seq = 0
    steps = int(round(duration_s / step_s)) + 1
    for k in range(steps):
        ts = round(k * step_s, 6)
        finger = k % 6
        if silent_finger is not None and finger == silent_finger and silent_from_s is not None and ts >= silent_from_s:
            if silent_until_s is None or ts < silent_until_s:
                continue
        lines.append(_tel_line(ts, finger, pos_mdeg=10000 + finger * 2000, cur_ma=400 + finger, temp_c=38, seq=seq))
        seq = (seq + 1) & 0xFF
    return lines


class TestFingerChannelStalls(unittest.TestCase):
    def test_01_silent_finger_channel_is_flagged_while_node_reports(self) -> None:
        lines = _round_robin(1.6, 0.02, silent_finger=3, silent_from_s=0.2, silent_until_s=1.2)
        rep = diagnose_candump_lines(lines, check_finger_stalls=True)
        self.assertFalse(rep["passed"], rep)
        codes = [f["code"] for f in rep["faults"]]
        self.assertIn("FINGER_HEARTBEAT_GAP", codes)
        gaps = [f for f in rep["faults"] if f["code"] == "FINGER_HEARTBEAT_GAP"]
        self.assertTrue(all("finger 3 " in f["detail"] for f in gaps), gaps)
        # The node itself never went quiet: only the channel is at fault.
        self.assertNotIn("HEARTBEAT_GAP", codes)
        self.assertNotIn("FINGER_SILENT_AT_END", codes)

    def test_02_healthy_round_robin_never_flags_a_channel(self) -> None:
        lines = _round_robin(1.2, 0.02)
        rep = diagnose_candump_lines(lines, check_finger_stalls=True)
        self.assertTrue(rep["passed"], rep)
        self.assertEqual(rep["fault_count"], 0)
        self.assertEqual(rep["stream_count"], 6)
        for st in rep["streams"]:
            self.assertLessEqual(st["max_gap_ms"], rep["finger_gap_cap_ms"])

    def test_03_channel_silent_at_end_of_capture_is_flagged(self) -> None:
        lines = _round_robin(1.0, 0.02, silent_finger=5, silent_from_s=0.2)
        rep = diagnose_candump_lines(lines, check_finger_stalls=True)
        self.assertFalse(rep["passed"], rep)
        silent = [f for f in rep["faults"] if f["code"] == "FINGER_SILENT_AT_END"]
        self.assertEqual(len(silent), 1, rep["faults"])
        self.assertIn("finger 5 ", silent[0]["detail"])
        self.assertEqual(silent[0]["line"], 0)

    def test_04_node_outage_is_not_double_reported_as_channel_stall(self) -> None:
        lines = [_tel_line(0.0, 0, seq=1), _tel_line(1.2, 0, seq=2)]
        rep = diagnose_candump_lines(lines, check_finger_stalls=True, max_heartbeat_gap_ms=100.0)
        codes = [f["code"] for f in rep["faults"]]
        self.assertIn("HEARTBEAT_GAP", codes)
        self.assertNotIn("FINGER_HEARTBEAT_GAP", codes)

    def test_05_finger_gap_override_needs_the_check_enabled(self) -> None:
        with self.assertRaises(ValueError):
            diagnose_candump_lines([], max_finger_gap_ms=250.0)
        with self.assertRaises(ValueError):
            diagnose_candump_lines([], check_finger_stalls=True, max_finger_gap_ms=0.0)
        with self.assertRaises(ValueError):
            diagnose_candump_lines([], check_finger_stalls="yes")  # type: ignore[arg-type]

    def test_06_custom_finger_gap_window_changes_the_verdict(self) -> None:
        lines = _round_robin(1.0, 0.02, silent_finger=2, silent_from_s=0.2, silent_until_s=0.45)
        wide = diagnose_candump_lines(lines, check_finger_stalls=True)
        self.assertTrue(wide["passed"], wide)  # default 6 x 100 ms = 600 ms window
        tight = diagnose_candump_lines(lines, check_finger_stalls=True, max_finger_gap_ms=150.0)
        self.assertFalse(tight["passed"], tight)
        self.assertTrue(any(f["code"] == "FINGER_HEARTBEAT_GAP" for f in tight["faults"]))

    def test_07_streams_summary_reports_channel_state(self) -> None:
        lines = [
            _tel_line(10.0, 0, pos_mdeg=12000, cur_ma=500, temp_c=40, seq=7),
            _tel_line(10.02, 1, pos_mdeg=34000, cur_ma=900, temp_c=52, seq=8),
            _tel_line(10.04, 0, pos_mdeg=22000, cur_ma=600, temp_c=44, seq=9),
        ]
        rep = diagnose_candump_lines(lines)
        self.assertEqual(rep["stream_count"], 2)
        f0 = next(s for s in rep["streams"] if s["finger_index"] == 0)
        self.assertEqual(f0["frames"], 2)
        self.assertEqual(f0["first_ms"], 0.0)
        self.assertEqual(f0["last_ms"], 40.0)
        self.assertEqual(f0["max_gap_ms"], 40.0)
        self.assertEqual(f0["last_angle_deg"], 22.0)
        self.assertEqual(f0["last_current_ma"], 600)
        self.assertEqual(f0["last_temp_c"], 44)
        self.assertEqual(f0["last_seq"], 9)
        self.assertEqual(f0["peak_temp_c"], 44)
        self.assertEqual(f0["peak_current_ma"], 600)
        self.assertEqual(rep["capture_duration_ms"], 40.0)
        self.assertIsNone(rep["finger_gap_cap_ms"])

    def test_08_streams_present_but_no_stall_faults_without_the_flag(self) -> None:
        lines = _round_robin(1.6, 0.02, silent_finger=3, silent_from_s=0.2, silent_until_s=1.2)
        rep = diagnose_candump_lines(lines)
        self.assertTrue(rep["passed"], rep)
        self.assertEqual(rep["stream_count"], 6)
        self.assertEqual(rep["fault_code_counts"], {})

    def test_09_fault_code_counts_aggregate_repeats(self) -> None:
        hot = [_tel_line(0.02 * i, i % 6, cur_ma=2900, temp_c=82, seq=i) for i in range(5)]
        rep = diagnose_candump_lines(hot)
        self.assertEqual(rep["fault_code_counts"]["OVER_TEMP"], 5)
        self.assertEqual(rep["fault_code_counts"]["OVER_CURRENT"], 5)
        self.assertEqual(rep["fault_count"], 10)
        self.assertFalse(rep["passed"])


class TestReplayTruncation(unittest.TestCase):
    def test_01_truncated_timeline_is_reported_as_truncated(self) -> None:
        lines = _round_robin(24.0, 0.02)
        rep = replay_candump_lines(lines, max_events=10)
        self.assertEqual(rep["events_decoded"], len(lines))
        self.assertEqual(rep["events_returned"], 10)
        self.assertEqual(rep["events_omitted"], len(lines) - 10)
        self.assertTrue(rep["timeline_truncated"])
        self.assertEqual(len(rep["timeline"]), 10)

    def test_02_full_timeline_by_default(self) -> None:
        lines = DUMP_PATH.read_text(encoding="utf-8").splitlines()
        rep = replay_candump_lines(lines)
        self.assertEqual(rep["events_returned"], rep["events_decoded"])
        self.assertEqual(rep["events_omitted"], 0)
        self.assertFalse(rep["timeline_truncated"])
        self.assertEqual(rep["events_decoded"], 6)

    def test_03_max_events_validation(self) -> None:
        for bad in (0, -3, True, 1.5):
            with self.assertRaises(ValueError):
                replay_candump_lines([], max_events=bad)  # type: ignore[arg-type]

    def test_04_timeline_entries_keep_their_shape(self) -> None:
        lines = [_tel_line(1.0, 0, seq=1), _cmd_line(1.02, 0, seq=2)]
        rep = replay_candump_lines(lines)
        self.assertEqual([e["kind"] for e in rep["timeline"]], ["telemetry", "command"])
        self.assertEqual(rep["timeline"][0]["angle_deg"], 10.0)
        self.assertEqual(rep["timeline"][1]["target_angle_deg"], 30.0)
        self.assertEqual(rep["timeline"][1]["max_current_ma"], 1200)
        self.assertIn("vcan0:node1:f0", rep["final_finger_state"])
        self.assertEqual(rep["diagnostics"]["stream_count"], 1)

    def test_05_replay_flags_a_stalled_channel_by_default(self) -> None:
        lines = _round_robin(1.6, 0.02, silent_finger=4, silent_from_s=0.2, silent_until_s=1.2)
        rep = replay_candump_lines(lines)
        self.assertFalse(rep["passed"], rep)
        self.assertTrue(any(f["code"] == "FINGER_HEARTBEAT_GAP" for f in rep["diagnostics"]["faults"]))


class TestExport(unittest.TestCase):
    def test_01_csv_layout(self) -> None:
        lines = [_tel_line(0.0, 0, seq=1), _cmd_line(0.02, 2, seq=2)]
        text, summary = export_capture(lines, fmt="csv", source="unit.log")
        rows = text.splitlines()
        self.assertEqual(rows[0], "# dexhand-can-protocol-tools capture export (CSV)")
        self.assertEqual(rows[1], "# source: unit.log")
        self.assertEqual(rows[2], "# rows: 2  skipped_lines: 0  undecodable_frames: 0")
        self.assertEqual(rows[3], "# columns: " + ",".join(CSV_COLUMNS))
        self.assertEqual(rows[4], ",".join(CSV_COLUMNS))
        tel = rows[5].split(",")
        self.assertEqual(tel[0], "0.0")
        self.assertEqual(tel[1], "telemetry")
        self.assertEqual(tel[4], "0")
        self.assertEqual(tel[5], "10.0")
        self.assertEqual(tel[6], "")
        self.assertEqual(tel[7], "400")
        self.assertEqual(tel[8], "")
        self.assertEqual(tel[9], "38")
        cmd = rows[6].split(",")
        self.assertEqual(cmd[1], "command")
        self.assertEqual(cmd[4], "2")
        self.assertEqual(cmd[5], "")
        self.assertEqual(cmd[6], "30.0")
        self.assertEqual(cmd[7], "")
        self.assertEqual(cmd[8], "1200")
        self.assertEqual(summary["telemetry_rows"], 1)
        self.assertEqual(summary["command_rows"], 1)

    def test_02_csv_uses_lf_endings(self) -> None:
        text, _ = export_capture([_tel_line(0.0, 0, seq=1)], fmt="csv")
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text.count("\n"), 5)

    def test_03_jsonl_rows_are_plain_objects(self) -> None:
        lines = [_tel_line(0.0, 0, seq=1), _cmd_line(0.02, 2, seq=2), "garbage"]
        text, summary = export_capture(lines, fmt="jsonl")
        rows = [json.loads(ln) for ln in text.splitlines()]
        self.assertEqual([r["kind"] for r in rows], ["telemetry", "command"])
        self.assertEqual(rows[0]["finger_index"], 0)
        self.assertNotIn("#", text)
        self.assertEqual(summary["rows"], 2)

    def test_04_malformed_and_undecodable_lines_are_counted_not_dropped(self) -> None:
        good = _tel_line(0.0, 0, seq=1)
        bad_frame = encode_hand_telemetry(HandTelemetry(1, 1, 10000, 400, 38, 2))
        corrupt = CanFrame(bad_frame.arbitration_id, bad_frame.data[:-1] + bytes([bad_frame.data[-1] ^ 0xFF]))
        lines = [good, "garbage line", "(1.0) vcan0 301#00", f"(0.02) vcan0 {corrupt.to_candump_payload()}", ""]
        entries, skipped, undecodable = decode_capture(lines)
        self.assertEqual(len(entries), 1)
        self.assertEqual(skipped, 1)  # "garbage line" is not a candump line at all
        self.assertEqual(undecodable, 2)  # DLC-0 telemetry and the corrupted CRC frame are frames, not hand data
        text, summary = export_capture(lines, fmt="csv")
        self.assertEqual(text.splitlines()[1], "# rows: 1  skipped_lines: 1  undecodable_frames: 2")
        self.assertEqual(summary["skipped_lines"], 1)
        self.assertEqual(summary["undecodable_frames"], 2)

    def test_05_render_helpers_agree_with_decode(self) -> None:
        lines = [_tel_line(0.0, 0, seq=1)]
        entries, _, _ = decode_capture(lines)
        self.assertEqual(render_csv(entries).splitlines()[1], "# rows: 1  skipped_lines: 0  undecodable_frames: 0")
        self.assertEqual(json.loads(render_jsonl(entries).strip())["seq"], 1)

    def test_06_empty_capture_exports_header_only(self) -> None:
        text, summary = export_capture(["# only comments"], fmt="csv")
        self.assertEqual(summary["rows"], 0)
        self.assertEqual(text.count("\n"), 4)

    def test_07_unknown_format_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            export_capture([], fmt="xlsx")

    def test_08_csv_keeps_float_precision(self) -> None:
        entry = {
            "kind": "telemetry",
            "iface": "can0",
            "node_id": 1,
            "finger_index": 0,
            "t_ms": 1.5,
            "angle_deg": 40.5,
            "current_ma": 400,
            "temp_c": 38,
            "seq": 3,
        }
        self.assertIn(",40.5,", render_csv([entry]))


class TestExportCli(unittest.TestCase):
    def test_01_export_to_stdout(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["export", "--dump", str(DUMP_PATH)])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertTrue(out.startswith("# dexhand-can-protocol-tools capture export (CSV)"))
        self.assertIn("telemetry", out)

    def test_02_export_jsonl_to_file_prints_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "capture.jsonl"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["export", "--dump", str(DUMP_PATH), "--format", "jsonl", "--out", str(out_path)])
            self.assertEqual(rc, 0)
            summary = json.loads(buf.getvalue())
            self.assertEqual(summary["format"], "jsonl")
            self.assertEqual(summary["rows"], 6)
            data = out_path.read_bytes()
            self.assertNotIn(b"\r", data)
            self.assertEqual(len(data.splitlines()), 6)

    def test_03_export_missing_dump_reports_structured_error(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["export", "--dump", "/nonexistent/capture.log"])
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["passed"])
        self.assertIn("error", payload)

    def test_04_diagnose_check_stalls_switches_the_verdict(self) -> None:
        lines = _round_robin(1.6, 0.02, silent_finger=3, silent_from_s=0.2, silent_until_s=1.2)
        with tempfile.TemporaryDirectory() as td:
            dump = Path(td) / "stalled.log"
            dump.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli_main(["diagnose", "--dump", str(dump), "--strict"]), 0)
                self.assertEqual(cli_main(["diagnose", "--dump", str(dump), "--strict", "--check-stalls"]), 1)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli_main(["diagnose", "--dump", str(dump), "--max-finger-gap-ms", "150"]), 0)
            self.assertFalse(json.loads(buf.getvalue())["passed"])

    def test_05_replay_max_events_and_all_events(self) -> None:
        lines = _round_robin(2.0, 0.02)
        with tempfile.TemporaryDirectory() as td:
            dump = Path(td) / "long.log"
            dump.write_text("\n".join(lines) + "\n", encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli_main(["replay", "--dump", str(dump), "--max-events", "3"]), 0)
            rep = json.loads(buf.getvalue())
            self.assertTrue(rep["timeline_truncated"])
            self.assertEqual(len(rep["timeline"]), 3)
            self.assertEqual(rep["events_omitted"], rep["events_decoded"] - 3)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli_main(["replay", "--dump", str(dump), "--all-events"]), 0)
            rep = json.loads(buf.getvalue())
            self.assertFalse(rep["timeline_truncated"])
            self.assertEqual(len(rep["timeline"]), rep["events_decoded"])

    def test_06_invalid_max_events_is_a_usage_error(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            cli_main(["replay", "--dump", str(DUMP_PATH), "--max-events", "0"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
