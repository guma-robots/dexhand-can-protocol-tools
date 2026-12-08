"""CLI for dexhand-can-protocol-tools (`dexhand-can` / `dexhand-can-cli`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

from .candump_diag import diagnose_candump_lines, replay_candump_lines
from .export import EXPORT_FORMATS, export_capture
from .protocol import FingerCommand, decode_finger_command, encode_finger_command
from .server import create_dexhand_server

REPLAY_DEFAULT_MAX_EVENTS = 500


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {text!r}")
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer >= 1, got {value}")
    return value


def _write_stdout(text: str) -> None:
    """Write payload text to stdout, tolerating a closed pipe (`| head`) without a traceback."""
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dexhand-can",
        description="Linux SocketCAN & loopback CAN 2.0 dexterous hand testbench, codec, and candump diagnoser.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_srv = sub.add_parser("serve", help="Start the local HTTP + SSE interactive dexterous hand testbench.")
    p_srv.add_argument("--backend", choices=["loopback", "socketcan"], default="loopback", help="CAN bus backend (default: loopback).")
    p_srv.add_argument("--iface", default="vcan0", help="SocketCAN interface name (e.g., can0 or vcan0; default: vcan0).")
    p_srv.add_argument("--node-id", type=int, default=1, help="Hand CAN node ID in [0, 15] (default: 1).")
    p_srv.add_argument("--host", default="127.0.0.1", help="IPv4 loopback bind host (default: 127.0.0.1; use ssh -L for remote access).")
    p_srv.add_argument("--port", type=int, default=8877, help="Bind port (default: 8877).")
    p_srv.add_argument("--max-current-ma", type=int, default=2200, help="Per-finger current cap in [0, 2700] mA (default: 2200).")
    p_srv.add_argument("--max-temp-c", type=float, default=75.0, help="Thermal fault limit in C (default: 75.0).")
    p_srv.add_argument("--auth-token", default=None, help="Bearer token (auto-generated for --backend socketcan).")
    p_srv.add_argument("--read-only", action="store_true", help="Force read-only monitoring (E-stop safe-open remains active).")
    p_srv.add_argument("--allow-tx", action="store_true", help="Explicitly enable CAN TX commands when using --backend socketcan.")

    p_diag = sub.add_parser("diagnose", help="Audit a SocketCAN candump log file for CRC, heartbeat, drop, temp, and current faults.")
    p_diag.add_argument("--dump", type=Path, required=True)
    p_diag.add_argument("--max-gap-ms", type=float, default=100.0)
    p_diag.add_argument("--max-temp-c", type=float, default=75.0)
    p_diag.add_argument("--max-current-ma", type=float, default=2500.0)
    p_diag.add_argument("--check-drops", action="store_true", help="Flag uint8 sequence gaps/duplicates as dropped-frame faults")
    p_diag.add_argument(
        "--check-stalls",
        action="store_true",
        help="Audit each finger channel separately, so one dead sensor on a reporting node is flagged",
    )
    p_diag.add_argument(
        "--max-finger-gap-ms",
        type=float,
        default=None,
        help="Per-finger channel silence window in ms (default: 6 x --max-gap-ms; implies --check-stalls)",
    )
    p_diag.add_argument("--strict", action="store_true", help="Exit 1 when any CAN anomaly or CRC fault is found")

    p_rep = sub.add_parser("replay", help="Replay a SocketCAN candump log into a per-finger timeline + drop/over-current report.")
    p_rep.add_argument("--dump", type=Path, required=True)
    p_rep.add_argument("--max-gap-ms", type=float, default=100.0)
    p_rep.add_argument("--max-temp-c", type=float, default=75.0)
    p_rep.add_argument("--max-current-ma", type=float, default=2500.0)
    p_rep.add_argument(
        "--max-events",
        type=_positive_int,
        default=REPLAY_DEFAULT_MAX_EVENTS,
        help=f"Maximum timeline entries to return (default: {REPLAY_DEFAULT_MAX_EVENTS}; the report says how many were omitted)",
    )
    p_rep.add_argument("--all-events", action="store_true", help="Return the complete timeline regardless of --max-events")
    p_rep.add_argument("--strict", action="store_true", help="Exit 1 when any diagnostic fault is found")

    p_exp = sub.add_parser("export", help="Convert a candump capture into CSV or JSONL rows for plotting and diffing.")
    p_exp.add_argument("--dump", type=Path, required=True)
    p_exp.add_argument("--format", choices=list(EXPORT_FORMATS), default="csv", help="Output format (default: csv)")
    p_exp.add_argument("--out", type=Path, default=None, help="Write to this file instead of stdout")

    sub.add_parser("roundtrip-demo", help="Run a deterministic in-memory CAN command encode/decode CRC-8 check.")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "serve":
            ro_opt: Optional[bool]
            if args.read_only:
                ro_opt = True
            elif args.backend == "socketcan":
                ro_opt = not args.allow_tx
            else:
                ro_opt = False

            server = create_dexhand_server(
                host=args.host,
                port=args.port,
                backend=args.backend,
                iface=args.iface,
                node_id=args.node_id,
                read_only=ro_opt,
                max_current_ma=args.max_current_ma,
                max_temp_c=args.max_temp_c,
                auth_token=args.auth_token,
            )
            actual_host, actual_port = server.server_address[:2]
            print(
                f"[dexhand-can v2.1.0] backend={args.backend} iface={args.iface} node={args.node_id} "
                f"read_only={server.backend.read_only} auth_required={bool(server.auth_token)} "
                f"listening on http://{actual_host}:{actual_port}",
                flush=True,
            )
            if server.auth_token and not args.auth_token:
                print(f"[AUTH] Ephemeral Bearer token generated for this session: {server.auth_token}", file=sys.stderr, flush=True)
            try:
                server.serve_forever(poll_interval=0.2)
            except KeyboardInterrupt:
                pass
            finally:
                server.shutdown()
                server.backend.stop()
                server.server_close()
            return 0

        if args.cmd == "roundtrip-demo":
            cmd = FingerCommand(node_id=1, finger_index=0, target_pos_mdeg=45000, max_current_ma=1200, seq=7)
            frame = encode_finger_command(cmd)
            decoded = decode_finger_command(frame)
            print(
                json.dumps(
                    {
                        "passed": decoded == cmd,
                        "candump_frame": frame.to_candump_payload(),
                        "node_id": decoded.node_id,
                        "target_pos_mdeg": decoded.target_pos_mdeg,
                    },
                    indent=2,
                )
            )
            return 0 if decoded == cmd else 1

        lines = args.dump.read_text(encoding="utf-8").splitlines()
        if args.cmd == "export":
            text, summary = export_capture(lines, fmt=args.format, source=str(args.dump))
            if args.out is not None:
                args.out.write_text(text, encoding="utf-8", newline="")
                print(json.dumps(summary, indent=2))
            else:
                _write_stdout(text)
            return 0
        if args.cmd == "replay":
            rep = replay_candump_lines(
                lines,
                max_heartbeat_gap_ms=args.max_gap_ms,
                max_temp_c=args.max_temp_c,
                max_current_ma=args.max_current_ma,
                max_events=None if args.all_events else args.max_events,
            )
        else:
            rep = diagnose_candump_lines(
                lines,
                max_heartbeat_gap_ms=args.max_gap_ms,
                max_temp_c=args.max_temp_c,
                max_current_ma=args.max_current_ma,
                check_seq_drops=args.check_drops,
                check_finger_stalls=args.check_stalls or args.max_finger_gap_ms is not None,
                max_finger_gap_ms=args.max_finger_gap_ms,
            )

    except (ValueError, RuntimeError, OverflowError, OSError, UnicodeDecodeError) as exc:
        print(json.dumps({"schema": "guma_dexhand_can_cli/2.1.0", "passed": False, "error": str(exc)}, indent=2))
        return 2 if args.cmd == "serve" else 1

    print(json.dumps(rep, indent=2))
    if args.strict and not rep["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
