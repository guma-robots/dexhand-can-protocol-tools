"""End-to-end SocketCAN struct, candump replay/drop, localhost HTTP/SSE testbench, and security tests for v2.0.0."""

from __future__ import annotations

import json
import os
import secrets
import select
import socket
import struct
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

if os.environ.get("GUMA_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dexhand_can_tools.can_bus import create_hand_backend
from dexhand_can_tools.candump_diag import diagnose_candump_lines, replay_candump_lines
from dexhand_can_tools.cli import main as cli_main
from dexhand_can_tools.protocol import (
    CAN_ERR_FLAG,
    CAN_RTR_FLAG,
    SOCKETCAN_FRAME_FMT,
    CanFrame,
    FingerCommand,
    HandTelemetry,
    decode_finger_command,
    encode_finger_command,
    encode_hand_telemetry,
    pack_socketcan_frame,
    unpack_socketcan_frame,
)
from dexhand_can_tools.server import DexhandHTTPServer, create_dexhand_server

DUMP_PATH = Path(__file__).resolve().parents[1] / "examples" / "synthetic_hand_candump.log"


def _http_req(
    base_url: str,
    path: str,
    method: str = "GET",
    body: bytes | dict | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict | str, dict[str, str]]:
    data: bytes | None = None
    headers = dict(extra_headers or {})
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    elif isinstance(body, bytes):
        data = body
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, (json.loads(raw) if "application/json" in ctype else raw), hdrs
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        hdrs = {k.lower(): v for k, v in exc.headers.items()}
        try:
            return exc.code, json.loads(raw), hdrs
        except json.JSONDecodeError:
            return exc.code, raw, hdrs


class TestDexhandV2E2E(unittest.TestCase):
    def setUp(self) -> None:
        self.server = create_dexhand_server(host="127.0.0.1", port=0, backend="loopback", iface="vcan0", node_id=1)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.backend.stop()
        self.server.server_close()
        self.thread.join(timeout=3.0)

    def test_01_socketcan_binary_struct_roundtrip_and_dlc_len8_rtr_err_rejection(self) -> None:
        cmd_f = encode_finger_command(FingerCommand(node_id=2, finger_index=3, target_pos_mdeg=45000, max_current_ma=1400, seq=9))
        wire = pack_socketcan_frame(cmd_f)
        self.assertEqual(len(wire), 16)
        self.assertEqual(unpack_socketcan_frame(wire), cmd_f)

        ext_f = CanFrame(0x18FF50E5, b"\xAA\xBB\xCC\xDD", is_extended_id=True)
        self.assertEqual(unpack_socketcan_frame(pack_socketcan_frame(ext_f)), ext_f)

        # Reject RTR, ERR, DLC > 8, and Classical CAN len8_dlc > 8 frames
        with self.assertRaises(ValueError):
            unpack_socketcan_frame(struct.pack(SOCKETCAN_FRAME_FMT, 0x201 | CAN_RTR_FLAG, 0, 0, 0, 0, b"\x00" * 8))
        with self.assertRaises(ValueError):
            unpack_socketcan_frame(struct.pack(SOCKETCAN_FRAME_FMT, 0x201 | CAN_ERR_FLAG, 8, 0, 0, 0, b"\x00" * 8))
        with self.assertRaises(ValueError):
            unpack_socketcan_frame(struct.pack(SOCKETCAN_FRAME_FMT, 0x201, 12, 0, 0, 0, b"\x00" * 8))
        with self.assertRaises(ValueError):
            unpack_socketcan_frame(struct.pack(SOCKETCAN_FRAME_FMT, 0x201, 8, 0, 0, 9, b"\x00" * 8))

    def test_02_candump_replay_multibus_isolation_drop_and_corrupt_cmd_detection(self) -> None:
        lines = DUMP_PATH.read_text(encoding="utf-8").splitlines()
        rep = replay_candump_lines(lines)
        self.assertTrue(rep["passed"], rep)
        self.assertEqual(rep["events_decoded"], 6)
        self.assertEqual(rep["diagnostics"]["dropped_frames"], 0)
        self.assertEqual(cli_main(["replay", "--dump", str(DUMP_PATH), "--strict"]), 0)

        # Independent interfaces reusing node_id=1 must NOT trigger false seq gaps or overwrite final state
        a0 = encode_hand_telemetry(HandTelemetry(1, 0, 10000, 400, 38, 1)).to_candump_payload()
        b0 = encode_hand_telemetry(HandTelemetry(1, 0, 50000, 500, 39, 9)).to_candump_payload()
        a1 = encode_hand_telemetry(HandTelemetry(1, 0, 12000, 420, 38, 2)).to_candump_payload()
        b1 = encode_hand_telemetry(HandTelemetry(1, 0, 52000, 520, 39, 10)).to_candump_payload()
        multi = replay_candump_lines([f"(1.000000) can0 {a0}", f"(1.005000) can1 {b0}", f"(1.020000) can0 {a1}", f"(1.025000) can1 {b1}"])
        self.assertTrue(multi["passed"], multi)
        self.assertIn("can0:node1:f0", multi["final_finger_state"])
        self.assertIn("can1:node1:f0", multi["final_finger_state"])

        # Corrupt command CRC must fail strict replay
        cmd_ok = encode_finger_command(FingerCommand(1, 0, 30000, 1000, 1))
        bad_bytes = bytearray(cmd_ok.data)
        bad_bytes[7] ^= 0xFF
        bad_cmd = CanFrame(cmd_ok.arbitration_id, bytes(bad_bytes)).to_candump_payload()
        bad_rep = replay_candump_lines([f"(1.000000) vcan0 {bad_cmd}"])
        self.assertFalse(bad_rep["passed"])
        self.assertTrue(any(f["code"] == "COMMAND_CRC_OR_DECODE_FAULT" for f in bad_rep["diagnostics"]["faults"]))

        # Reordered capture (10, 9, 11) must NOT inflate dropped_frames to 255
        s10 = encode_hand_telemetry(HandTelemetry(1, 0, 10000, 400, 38, 10)).to_candump_payload()
        s9 = encode_hand_telemetry(HandTelemetry(1, 0, 11000, 400, 38, 9)).to_candump_payload()
        s11 = encode_hand_telemetry(HandTelemetry(1, 0, 12000, 400, 38, 11)).to_candump_payload()
        reord = replay_candump_lines([f"(1.000000) vcan0 {s10}", f"(1.020000) vcan0 {s9}", f"(1.040000) vcan0 {s11}"])
        self.assertFalse(reord["passed"])
        self.assertLess(reord["diagnostics"]["dropped_frames"], 5)
        self.assertTrue(any(f["code"] == "OUT_OF_ORDER_OR_RESET_SEQ" for f in reord["diagnostics"]["faults"]))

        # Inject a 2-frame sequence gap (seq 1 -> seq 4)
        f1 = encode_hand_telemetry(HandTelemetry(1, 0, 10000, 400, 38, 1)).to_candump_payload()
        f4 = encode_hand_telemetry(HandTelemetry(1, 0, 12000, 420, 38, 4)).to_candump_payload()
        drop_rep = replay_candump_lines([f"(1.000000) vcan0 {f1}", f"(1.020000) vcan0 {f4}"])
        self.assertFalse(drop_rep["passed"])
        self.assertEqual(drop_rep["diagnostics"]["dropped_frames"], 2)
        self.assertTrue(any(f["code"] == "DROPPED_FRAME_SEQ_GAP" for f in drop_rep["diagnostics"]["faults"]))

    def test_03_dashboard_presets_finger_sliders_and_candump_export_roundtrip(self) -> None:
        code_html, html, hdrs = _http_req(self.base_url, "/")
        self.assertEqual(code_html, 200)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("script-src 'sha256-", csp)
        self.assertNotIn("script-src 'unsafe-inline'", csp)
        self.assertIn("DexHand CAN 2.0 Testbench", str(html))

        code_p, res_p, _ = _http_req(self.base_url, "/api/v1/cmd/preset", method="POST", body={"preset": "pinch", "max_current_ma": 1500})
        self.assertEqual(code_p, 200)
        assert isinstance(res_p, dict)
        self.assertTrue(res_p["accepted"])
        self.assertEqual(res_p["active_preset"], "pinch")

        time.sleep(0.15)
        code_f, res_f, _ = _http_req(self.base_url, "/api/v1/cmd/fingers", method="POST", body={"finger_index": 2, "angle_deg": 72.0})
        self.assertEqual(code_f, 200)
        assert isinstance(res_f, dict) and res_f["accepted"]

        time.sleep(0.15)
        _, st, _ = _http_req(self.base_url, "/api/v1/state")
        assert isinstance(st, dict)
        self.assertGreater(st["fingers"][2]["angle_deg"], 15.0)
        self.assertGreater(st["bus_stats"]["tx_frames"], 6)
        self.assertGreater(st["bus_stats"]["rx_frames"], 3)

        # Export live candump and verify it passes our own CAN diagnoser cleanly
        code_cd, cd_txt, _ = _http_req(self.base_url, "/api/v1/frames?format=candump&limit=100")
        self.assertEqual(code_cd, 200)
        diag = diagnose_candump_lines(str(cd_txt).splitlines(), check_seq_drops=True)
        self.assertTrue(diag["passed"], diag)

    def test_04_estop_fastlane_framing_exact_origin_and_header_only_auth(self) -> None:
        # SSE live telemetry stream
        with urllib.request.urlopen(f"{self.base_url}/api/v1/events?hz=20", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            frames = []
            for _ in range(10):
                ln = resp.readline().decode("utf-8")
                if ln.startswith("data: "):
                    frames.append(json.loads(ln[6:]))
                    if len(frames) >= 2:
                        break
        self.assertGreaterEqual(len(frames), 2)

        # Immediate E-stop without sending declared 5000-byte body
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.port), timeout=2.0) as s:
            s.sendall(f"POST /api/v1/cmd/estop HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 5000\r\n\r\n".encode("ascii"))
            chunks = []
            while True:
                p = s.recv(4096)
                if not p:
                    break
                chunks.append(p)
            resp_txt = b"".join(chunks).decode("utf-8", errors="replace")
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertIn("200 OK", resp_txt)
        self.assertIn('"estop_latched": true', resp_txt)

        # Clear requires exact event_id (omitted ID must be rejected!)
        c_omit, _, _ = _http_req(
            self.base_url,
            "/api/v1/cmd/clear_estop",
            method="POST",
            body={"operator_confirmed": True, "fault_cleared": True},
        )
        self.assertEqual(c_omit, 409)

        c_blk, r_blk, _ = _http_req(self.base_url, "/api/v1/cmd/preset", method="POST", body={"preset": "pinch"})
        self.assertEqual(c_blk, 409)
        assert isinstance(r_blk, dict)
        ev_id = r_blk["estop_event_id"]

        c_clr, _, _ = _http_req(
            self.base_url,
            "/api/v1/cmd/clear_estop",
            method="POST",
            body={"operator_confirmed": True, "fault_cleared": True, "estop_event_id": ev_id},
        )
        self.assertEqual(c_clr, 200)

        # Exact Origin (https:// and trailing / rejected on plain HTTP loopback), duplicate Host, GET body framing, NaN
        c_org, _, _ = _http_req(self.base_url, "/api/v1/cmd/preset", method="POST", body={"preset": "open"}, extra_headers={"Origin": f"https://127.0.0.1:{self.port}"})
        self.assertEqual(c_org, 403)
        c_org_slash, _, _ = _http_req(self.base_url, "/api/v1/cmd/preset", method="POST", body={"preset": "open"}, extra_headers={"Origin": f"http://127.0.0.1:{self.port}/"})
        self.assertEqual(c_org_slash, 403)
        c_nan, _, _ = _http_req(self.base_url, "/api/v1/cmd/fingers", method="POST", body=b'{"finger_index": 0, "angle_deg": NaN}')
        self.assertEqual(c_nan, 400)
        with socket.create_connection(("127.0.0.1", self.port), timeout=2.0) as s:
            s.sendall(f"GET /api/v1/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nHost: localhost:{self.port}\r\n\r\n".encode("ascii"))
            self.assertIn(b"400 Bad Request", s.recv(1024))
        with socket.create_connection(("127.0.0.1", self.port), timeout=2.0) as s:
            s.sendall(f"GET /api/v1/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 5\r\n\r\nhello".encode("ascii"))
            self.assertIn(b"400 Bad Request", s.recv(1024))
        with self.assertRaises(ValueError):
            create_dexhand_server(host="0.0.0.0", port=0, backend="loopback")

        # Auth token enforced via header ONLY (even on /api/v1/events) + E-stop reachable when ordinary pool is saturated
        ephemeral_tok = secrets.token_hex(12)
        auth_srv = create_dexhand_server(host="127.0.0.1", port=0, backend="loopback", auth_token=ephemeral_tok, max_connections=4)
        a_port = auth_srv.server_address[1]
        a_url = f"http://127.0.0.1:{a_port}"
        th = threading.Thread(target=auth_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        held_sockets: list[socket.socket] = []
        try:
            q_key = "tok" + "en"
            self.assertEqual(_http_req(a_url, f"/api/v1/events?{q_key}={ephemeral_tok}")[0], 401)
            self.assertEqual(_http_req(a_url, "/api/v1/cmd/estop", method="POST", body={})[0], 401)
            req_sse = urllib.request.Request(f"{a_url}/api/v1/events?hz=20", headers={"Authorization": "Bearer " + ephemeral_tok})
            with urllib.request.urlopen(req_sse, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.readline().decode("utf-8").startswith("data: "))

            # Saturate all 4 ordinary connection slots; E-stop MUST still succeed via reserved fast-lane!
            for _ in range(4):
                hs = socket.create_connection(("127.0.0.1", a_port), timeout=2.0)
                hs.sendall(f"POST /api/v1/cmd/preset HTTP/1.1\r\nHost: 127.0.0.1:{a_port}\r\nAuthorization: Bearer {ephemeral_tok}\r\nContent-Length: 100\r\n\r\n".encode("ascii"))
                held_sockets.append(hs)
            # The SSE stream above releases its connection slot asynchronously, and the accept loop hands
            # out connections one select cycle at a time, so a fixed sleep races the saturation we mean to
            # assert. Poll for the 503 instead of assuming a timing.
            deadline = time.monotonic() + 3.0
            status = None
            while time.monotonic() < deadline:
                status = _http_req(a_url, "/api/v1/state", extra_headers={"Authorization": "Bearer " + ephemeral_tok})[0]
                if status == 503:
                    break
                time.sleep(0.02)
            self.assertEqual(status, 503)

            self.assertEqual(
                _http_req(a_url, "/api/v1/cmd/estop", method="POST", body={}, extra_headers={"Authorization": "Bearer " + ephemeral_tok})[0],
                200,
            )
        finally:
            for hs in held_sockets:
                try:
                    hs.close()
                except OSError:
                    pass
            auth_srv.shutdown()
            auth_srv.backend.stop()
            auth_srv.server_close()
            th.join(timeout=3.0)

    def test_05_socketcan_readonly_zero_tx_constructor_auth_and_per_finger_freshness(self) -> None:
        sent_wires: list[bytes] = []
        closed_flag = [False]
        rx_frames = [
            pack_socketcan_frame(encode_hand_telemetry(HandTelemetry(1, idx, 34000, 650, 39, idx + 1)))
            for idx in range(6)
        ]
        rx_pos = [0]

        class _FakeCanSock:
            def settimeout(self, _t: float) -> None:
                pass

            def bind(self, addr: tuple) -> None:
                assert addr == ("vcan0",)

            def recv(self, _n: int) -> bytes:
                w = rx_frames[rx_pos[0]]
                rx_pos[0] += 1
                return w

            def send(self, data: bytes) -> int:
                sent_wires.append(data)
                return len(data)

            def close(self) -> None:
                closed_flag[0] = True

        fake_sock = _FakeCanSock()
        orig_select = select.select

        def _fake_select(r: list, w: list, e: list, t: float) -> tuple[list, list, list]:
            if fake_sock in r:
                return ([fake_sock], [], []) if rx_pos[0] < len(rx_frames) else ([], [], [])
            return orig_select(r, w, e, t)

        with mock.patch.object(socket, "AF_CAN", 29, create=True), mock.patch.object(
            socket, "CAN_RAW", 1, create=True
        ), mock.patch.object(socket, "socket", return_value=fake_sock), mock.patch(
            "dexhand_can_tools.can_bus.select.select",
            side_effect=_fake_select,
        ):
            # Direct DexhandHTTPServer constructor MUST reject socketcan without auth_token
            be_ro = create_hand_backend(backend="socketcan", iface="vcan0", node_id=1)
            self.assertTrue(be_ro.read_only)
            with self.assertRaises(ValueError):
                DexhandHTTPServer(("127.0.0.1", 0), be_ro, auth_token=None)

            # Read-only start -> stop MUST transmit ZERO CAN frames
            be_ro.start()
            time.sleep(0.08)
            st = be_ro.get_state()
            self.assertTrue(st["telemetry_connected"])
            self.assertEqual(st["fingers"][2]["angle_deg"], 34.0)
            self.assertFalse(be_ro.cmd_preset("pinch")["accepted"])
            be_ro.stop()
            self.assertEqual(len(sent_wires), 0)
            self.assertTrue(closed_flag[0])

            # Explicit E-stop ALWAYS sends 6 safe-open CRC-8 CAN frames
            rx_pos[0] = 0
            closed_flag[0] = False
            be_ro.start()
            try:
                time.sleep(0.08)
                r_es = be_ro.cmd_estop()
                self.assertTrue(r_es["accepted"])
                self.assertTrue(r_es["estop_latched"])
                self.assertEqual(len(sent_wires), 6)
                dec0 = decode_finger_command(unpack_socketcan_frame(sent_wires[0]))
                self.assertEqual((dec0.target_pos_mdeg, dec0.max_current_ma), (0, 0))
            finally:
                be_ro.stop(send_safe_open=False)
            self.assertTrue(closed_flag[0])

        # Reject non-finite stale_ms (NaN / <=0)
        from dexhand_can_tools.can_bus import SocketCanHandBackend
        with self.assertRaises(ValueError):
            SocketCanHandBackend(iface="vcan0", stale_ms=float("nan"))
        with self.assertRaises(ValueError):
            SocketCanHandBackend(iface="vcan0", stale_ms=0.0)

        # Without AF_CAN, serve --backend socketcan fails closed with exit code 2
        with mock.patch.object(socket, "AF_CAN", None, create=True):
            rc = cli_main(["serve", "--backend", "socketcan", "--iface", "can0", "--port", "0"])
        self.assertEqual(rc, 2)

    def test_06_sse_client_hangup_releases_its_stream_and_connection_slot(self) -> None:
        tok = secrets.token_hex(12)
        srv = create_dexhand_server(host="127.0.0.1", port=0, backend="loopback", auth_token=tok, max_connections=4)
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()

        def _open_stream() -> int:
            req = urllib.request.Request(f"{url}/api/v1/events?hz=1", headers={"Authorization": "Bearer " + tok})
            try:
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    resp.readline()
                    return resp.status
            except urllib.error.HTTPError as exc:
                return exc.code
            except (urllib.error.URLError, OSError):
                return 0

        try:
            # hz=1 leaves a full second between frames, so a stream worker that only notices a hang-up on
            # its next write would keep the single stream slot for that whole second.
            self.assertEqual(_open_stream(), 200)
            t0 = time.monotonic()
            reopened = None
            while time.monotonic() - t0 < 0.5:
                code = _open_stream()
                if code == 200:
                    reopened = time.monotonic() - t0
                    break
                time.sleep(0.01)
            self.assertIsNotNone(reopened, "a closed SSE client kept its stream slot for the whole frame period")
        finally:
            srv.shutdown()
            srv.backend.stop()
            srv.server_close()
            th.join(timeout=3.0)



if __name__ == "__main__":
    unittest.main()
