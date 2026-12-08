"""Hardened pure-stdlib HTTP + SSE interactive testbench server (`dexhand-can serve`) for dexhand-can-protocol-tools."""

from __future__ import annotations

import hmac
import io
import ipaddress
import json
import secrets
import select
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .can_bus import CanHandBackend, _validate_angle_deg, _validate_current_ma, create_hand_backend
from .dashboard import DASHBOARD_HTML, DASHBOARD_SCRIPT_SHA256

MAX_HTTP_BODY_BYTES = 16384
MAX_HTTP_HEADER_BYTES = 32768
MAX_CONCURRENT_CONNECTIONS = 32
ESTOP_RESERVED_SLOTS = 8
HTTP_HEADER_DEADLINE_S = 2.0
HTTP_SOCKET_TIMEOUT_S = 5.0


def _canonicalize_ipv4_loopback_host(host: str) -> str:
    """Validate and canonicalize IPv4 loopback host (resolves 'localhost' -> '127.0.0.1' before binding)."""
    h = host.strip().lower()
    if h == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(h)
        if isinstance(addr, ipaddress.IPv4Address) and addr.is_loopback:
            return str(addr)
    except ValueError:
        pass
    raise ValueError(
        f"Plain HTTP server is restricted to IPv4 loopback hosts (127.0.0.1 / localhost), got {host!r}. "
        "Use an SSH tunnel (ssh -L) or TLS reverse proxy for remote access."
    )


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant {token!r} is rejected")


def _parse_strict_json_bytes(raw: bytes) -> Dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    if len(raw) > MAX_HTTP_BODY_BYTES:
        raise ValueError(f"Payload exceeds {MAX_HTTP_BODY_BYTES} bytes")
    try:
        obj = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise ValueError("JSON nesting depth exceeded safe limit") from exc
    if not isinstance(obj, dict):
        raise ValueError("JSON request body must be an object")
    return obj


class _PrefixReader:
    """Reads buffered body prefix bytes first, then transparently reads remaining bytes from the underlying rfile."""

    def __init__(self, prefix: bytes, stream: Any) -> None:
        self._buf = io.BytesIO(prefix)
        self._stream = stream

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._buf.read() + self._stream.read()
        head = self._buf.read(size)
        rem = size - len(head)
        if rem <= 0:
            return head
        return head + self._stream.read(rem)

    def readline(self, size: int = -1) -> bytes:
        line = self._buf.readline(size)
        if line.endswith(b"\n") or (size >= 0 and len(line) >= size):
            return line
        rem = -1 if size < 0 else (size - len(line))
        return line + self._stream.readline(rem)


def _read_http_head_with_deadline(sock: Any, deadline: float) -> Tuple[bytes, bytes]:
    """Read raw HTTP request-line + headers directly from socket under a strict absolute wall-clock deadline."""
    buf = bytearray()
    while True:
        idx = buf.find(b"\r\n\r\n")
        sep_len = 4
        if idx < 0:
            idx = buf.find(b"\n\n")
            sep_len = 2
        if idx >= 0:
            end = idx + sep_len
            return bytes(buf[:end]), bytes(buf[end:])
        if len(buf) >= MAX_HTTP_HEADER_BYTES:
            raise ValueError("HTTP_HEADERS_TOO_LARGE")
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError("HTTP header deadline exceeded")
        sock.settimeout(min(0.25, max(0.01, rem)))
        chunk = sock.recv(min(4096, MAX_HTTP_HEADER_BYTES - len(buf)))
        if not chunk:
            return bytes(buf), b""
        buf.extend(chunk)


class DexhandHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        backend: CanHandBackend,
        *,
        auth_token: Optional[str] = None,
        max_connections: int = MAX_CONCURRENT_CONNECTIONS,
    ) -> None:
        bind_host = _canonicalize_ipv4_loopback_host(server_address[0])
        bind_port = server_address[1]
        if isinstance(bind_port, bool) or not isinstance(bind_port, int) or not (0 <= bind_port <= 65535):
            raise ValueError(f"port must be an integer in [0, 65535], got {bind_port!r}")
        if backend.backend_name == "socketcan" and (not isinstance(auth_token, str) or not auth_token.strip()):
            raise ValueError("auth_token is mandatory when serving the socketcan backend.")

        self.backend = backend
        self.auth_token = auth_token.strip() if isinstance(auth_token, str) and auth_token.strip() else None
        self.shutdown_event = threading.Event()
        cap = max(4, int(max_connections))
        self._conn_sem = threading.BoundedSemaphore(cap)
        self._stream_sem = threading.BoundedSemaphore(max(1, cap // 4))
        self._estop_reserve_sem = threading.BoundedSemaphore(ESTOP_RESERVED_SLOTS)
        super().__init__((bind_host, bind_port), DexhandRequestHandler)
        bound_host, bound_port = self.server_address[:2]
        if not ipaddress.ip_address(bound_host).is_loopback:
            self.server_close()
            raise ValueError(f"Bound address {bound_host!r} is not loopback.")
        allowed = {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}", f"{bound_host}:{bound_port}"}
        if bound_port == 80:
            allowed |= {"127.0.0.1", "localhost", bound_host}
        self.allowed_hosts = frozenset(h.lower() for h in allowed)

    def _run_worker(self, request: Any, client_address: Any, estop_only: bool) -> None:
        try:
            self.RequestHandlerClass(request, client_address, self, estop_only=estop_only)  # type: ignore[call-arg]
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            if estop_only:
                self._estop_reserve_sem.release()
            else:
                self._conn_sem.release()

    def process_request(self, request: Any, client_address: Any) -> None:
        if self._conn_sem.acquire(blocking=False):
            t = threading.Thread(target=self._run_worker, args=(request, client_address, False), daemon=True)
            t.start()
            return
        # Ordinary HTTP pool saturated: admit on reserved E-stop fast-lane so E-stop stays reachable!
        if self._estop_reserve_sem.acquire(blocking=False):
            t = threading.Thread(target=self._run_worker, args=(request, client_address, True), daemon=True)
            t.start()
            return
        busy = b'{"accepted":false,"status":"SERVER_BUSY"}\n'
        try:
            request.settimeout(1.0)
            request.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(busy)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + busy
            )
        except OSError:
            pass
        self.shutdown_request(request)

    def shutdown(self) -> None:
        self.shutdown_event.set()
        super().shutdown()


class DexhandRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = HTTP_SOCKET_TIMEOUT_S

    def __init__(self, request: Any, client_address: Any, server: DexhandHTTPServer, *, estop_only: bool = False) -> None:
        self._estop_only = estop_only
        super().__init__(request, client_address, server)

    def setup(self) -> None:
        super().setup()
        self._pending_bytes = b""
        self.connection.settimeout(HTTP_HEADER_DEADLINE_S if self._estop_only else HTTP_SOCKET_TIMEOUT_S)

    def handle_one_request(self) -> None:
        """Enforce an absolute wall-clock header deadline directly on raw socket reads before dispatching."""
        orig_rfile = self.rfile
        deadline = time.monotonic() + HTTP_HEADER_DEADLINE_S
        try:
            if self._pending_bytes:
                buf = bytearray(self._pending_bytes)
                self._pending_bytes = b""
                while True:
                    idx = buf.find(b"\r\n\r\n")
                    sep_len = 4
                    if idx < 0:
                        idx = buf.find(b"\n\n")
                        sep_len = 2
                    if idx >= 0:
                        end = idx + sep_len
                        head_bytes, body_prefix = bytes(buf[:end]), bytes(buf[end:])
                        break
                    if len(buf) >= MAX_HTTP_HEADER_BYTES:
                        raise ValueError("HTTP_HEADERS_TOO_LARGE")
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        raise TimeoutError("HTTP header deadline exceeded")
                    self.connection.settimeout(min(0.25, max(0.01, rem)))
                    chunk = self.connection.recv(min(4096, MAX_HTTP_HEADER_BYTES - len(buf)))
                    if not chunk:
                        head_bytes, body_prefix = bytes(buf), b""
                        break
                    buf.extend(chunk)
            else:
                head_bytes, body_prefix = _read_http_head_with_deadline(self.connection, deadline)
        except ValueError:
            self._send_json(431, {"accepted": False, "status": "HEADERS_TOO_LARGE"}, close=True)
            return
        except (TimeoutError, OSError):
            self.close_connection = True
            return

        if not head_bytes:
            self.close_connection = True
            return

        head_io = io.BytesIO(head_bytes)
        self.rfile = head_io  # type: ignore[assignment]
        try:
            self.raw_requestline = head_io.readline(65537)
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                self.close_connection = True
                return
            if getattr(self.headers, "defects", None):
                self._send_json(400, {"accepted": False, "status": "MALFORMED_HEADERS"}, close=True)
                return
        finally:
            self.rfile = _PrefixReader(body_prefix, orig_rfile)  # type: ignore[assignment]
            try:
                self.connection.settimeout(HTTP_HEADER_DEADLINE_S if self._estop_only else HTTP_SOCKET_TIMEOUT_S)
            except OSError:
                pass

        mname = "do_" + self.command
        if not hasattr(self, mname):
            self.send_error(HTTPStatus.NOT_IMPLEMENTED, f"Unsupported method ({self.command!r})")
            self.close_connection = True
            return
        method = getattr(self, mname)
        method()
        # Preserve any unread pipelined bytes on keep-alive connections
        if not self.close_connection and isinstance(self.rfile, _PrefixReader):
            self._pending_bytes = self.rfile._buf.read()
        self.rfile = orig_rfile
        try:
            self.wfile.flush()
        except OSError:
            self.close_connection = True

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _add_security_headers(self) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'self'; script-src 'sha256-{DASHBOARD_SCRIPT_SHA256}'; "
            "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
        )

    def _send_json(self, code: int, payload: Dict[str, Any], *, close: bool = False) -> None:
        raw = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers()
        if close or self._estop_only:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            self.close_connection = True

    def _send_text(self, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        raw = text.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            self.close_connection = True

    def _check_host_and_origin(self) -> bool:
        srv: DexhandHTTPServer = self.server  # type: ignore[assignment]
        host_vals = self.headers.get_all("Host") or []
        if len(host_vals) != 1:
            self._send_json(400, {"accepted": False, "status": "INVALID_OR_DUPLICATE_HOST"}, close=True)
            return False
        host_hdr = host_vals[0].strip().lower()
        if not host_hdr or host_hdr not in srv.allowed_hosts:
            self._send_json(403, {"accepted": False, "status": "FORBIDDEN_HOST"}, close=True)
            return False

        origin_vals = self.headers.get_all("Origin") or []
        if len(origin_vals) > 1:
            self._send_json(400, {"accepted": False, "status": "DUPLICATE_ORIGIN"}, close=True)
            return False
        if len(origin_vals) == 1:
            origin = origin_vals[0].strip()
            if origin != f"http://{host_hdr}":
                self._send_json(403, {"accepted": False, "status": "FORBIDDEN_ORIGIN"}, close=True)
                return False
        return True

    def _check_auth(self) -> bool:
        """Require Authorization: Bearer <token> header whenever auth_token is configured (never URL query tokens)."""
        srv: DexhandHTTPServer = self.server  # type: ignore[assignment]
        expected = srv.auth_token
        if not expected:
            return True
        auth_vals = self.headers.get_all("Authorization") or []
        if len(auth_vals) != 1:
            self._send_json(401, {"accepted": False, "status": "UNAUTHORIZED"}, close=True)
            return False
        auth_hdr = auth_vals[0].strip()
        if not auth_hdr.lower().startswith("bearer "):
            self._send_json(401, {"accepted": False, "status": "UNAUTHORIZED"}, close=True)
            return False
        supplied = auth_hdr[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, expected):
            self._send_json(401, {"accepted": False, "status": "UNAUTHORIZED"}, close=True)
            return False
        return True

    def _validate_no_body_framing(self) -> bool:
        """Reject GET requests carrying Transfer-Encoding or non-zero/ambiguous Content-Length (RFC 9112)."""
        if self.headers.get("Transfer-Encoding") is not None:
            self._send_json(400, {"accepted": False, "status": "UNEXPECTED_TRANSFER_ENCODING"}, close=True)
            return False
        cl_headers = self.headers.get_all("Content-Length") or []
        if len(cl_headers) > 1:
            self._send_json(400, {"accepted": False, "status": "AMBIGUOUS_CONTENT_LENGTH"}, close=True)
            return False
        if len(cl_headers) == 1:
            cl_str = cl_headers[0].strip()
            if cl_str != "0":
                self._send_json(400, {"accepted": False, "status": "GET_BODY_NOT_ALLOWED"}, close=True)
                return False
        return True

    def do_GET(self) -> None:
        if self._estop_only:
            self._send_json(503, {"accepted": False, "status": "SERVER_BUSY"}, close=True)
            return
        if not self._check_host_and_origin():
            return
        if not self._validate_no_body_framing():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        srv: DexhandHTTPServer = self.server  # type: ignore[assignment]
        backend = srv.backend

        if path in ("/", "/index.html"):
            self._send_text(DASHBOARD_HTML, "text/html; charset=utf-8")
            return
        if path == "/api/v1/health":
            h = backend.get_health()
            h["version"] = "2.1.0"
            h["auth_required"] = bool(srv.auth_token)
            self._send_json(200, h)
            return
        if not self._check_auth():
            return
        if path == "/api/v1/state":
            self._send_json(200, backend.get_state())
            return
        if path == "/api/v1/frames":
            qs = parse_qs(parsed.query)
            try:
                limit = int(qs.get("limit", ["60"])[0])
            except ValueError:
                limit = 60
            if (qs.get("format", ["json"])[0]).lower() == "candump":
                self._send_text(backend.export_candump(limit=limit), "text/plain; charset=utf-8")
            else:
                self._send_json(200, {"frames": backend.get_frames(limit=limit)})
            return
        if path == "/api/v1/events":
            self._handle_sse(parsed.query)
            return
        self._send_json(404, {"error": "NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if self._estop_only and path != "/api/v1/cmd/estop":
            self._send_json(503, {"accepted": False, "status": "SERVER_BUSY"}, close=True)
            return
        if not self._check_host_and_origin():
            return
        if not self._check_auth():
            return
        backend: CanHandBackend = self.server.backend  # type: ignore[attr-defined]

        # Strict RFC 9112 framing header validation across ALL POST routes (including E-stop, without waiting for body)
        if self.headers.get("Transfer-Encoding") is not None:
            self._send_json(501, {"accepted": False, "status": "UNSUPPORTED_TRANSFER_ENCODING"}, close=True)
            return
        cl_headers = self.headers.get_all("Content-Length") or []
        if len(cl_headers) > 1:
            self._send_json(400, {"accepted": False, "status": "AMBIGUOUS_CONTENT_LENGTH"}, close=True)
            return
        clen = 0
        if len(cl_headers) == 1:
            cl_str = cl_headers[0].strip()
            if not cl_str.isascii() or not cl_str.isdigit() or len(cl_str) > 10:
                self._send_json(400, {"accepted": False, "status": "INVALID_CONTENT_LENGTH"}, close=True)
                return
            clen = int(cl_str)

        # Header-time immediate unconditional E-stop (NEVER waits for body, always closes connection)
        if path == "/api/v1/cmd/estop":
            res = backend.cmd_estop()
            self._send_json(200 if res.get("accepted") else 503, res, close=True)
            return

        if not path.startswith("/api/v1/cmd/"):
            self._send_json(404, {"error": "NOT_FOUND", "path": path}, close=True)
            return

        if clen > MAX_HTTP_BODY_BYTES:
            self._send_json(413, {"accepted": False, "status": "PAYLOAD_TOO_LARGE"}, close=True)
            return
        try:
            raw = self.rfile.read(clen) if clen > 0 else b""
        except (TimeoutError, OSError):
            self._send_json(408, {"accepted": False, "status": "REQUEST_BODY_TIMEOUT"}, close=True)
            return
        if len(raw) != clen:
            self._send_json(400, {"accepted": False, "status": "INCOMPLETE_BODY"}, close=True)
            return
        try:
            body = _parse_strict_json_bytes(raw)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"accepted": False, "status": "INVALID_JSON", "reason": str(exc)}, close=True)
            return

        cmd_name = path[len("/api/v1/cmd/"):]
        try:
            if cmd_name == "preset":
                preset = body.get("preset")
                if not isinstance(preset, str) or not preset.strip():
                    raise ValueError("preset must be a non-empty string")
                cur = None if "max_current_ma" not in body else _validate_current_ma(body["max_current_ma"])
                res = backend.cmd_preset(preset, max_current_ma=cur)
                self._send_json(200 if res.get("accepted") else 409, res)
                return
            if cmd_name == "fingers":
                cur = None if "max_current_ma" not in body else _validate_current_ma(body["max_current_ma"])
                targets: List[Optional[int]] = [None] * 6
                if "angles_deg" in body:
                    arr = body["angles_deg"]
                    if not isinstance(arr, list) or len(arr) != 6:
                        raise ValueError("angles_deg must be a 6-element list")
                    targets = [_validate_angle_deg(v, f"angles_deg[{i}]") for i, v in enumerate(arr)]
                elif "finger_index" in body and "angle_deg" in body:
                    fidx = body["finger_index"]
                    if isinstance(fidx, bool) or not isinstance(fidx, int) or not (0 <= fidx <= 5):
                        raise ValueError("finger_index must be an integer in [0, 5]")
                    targets[fidx] = _validate_angle_deg(body["angle_deg"], "angle_deg")
                else:
                    raise ValueError("Provide either 'angles_deg' (6 floats) or ('finger_index', 'angle_deg')")
                res = backend.cmd_fingers(targets, max_current_ma=cur)
                self._send_json(200 if res.get("accepted") else 409, res)
                return
            if cmd_name == "clear_estop":
                res = backend.cmd_clear_estop(
                    operator_confirmed=body.get("operator_confirmed", False),
                    fault_cleared=body.get("fault_cleared", False),
                    estop_event_id=body.get("estop_event_id"),
                )
                self._send_json(200 if res.get("accepted") else 409, res)
                return
            self._send_json(404, {"accepted": False, "status": "UNKNOWN_COMMAND"})
        except ValueError as exc:
            self._send_json(400, {"accepted": False, "status": "INVALID_PARAMETER", "reason": str(exc)})

    def _handle_sse(self, query: str) -> None:
        srv: DexhandHTTPServer = self.server  # type: ignore[assignment]
        if not srv._stream_sem.acquire(blocking=False):
            self._send_json(503, {"accepted": False, "status": "STREAM_CAPACITY_REACHED"}, close=True)
            return
        try:
            qs = parse_qs(query)
            try:
                hz = max(1.0, min(20.0, float(qs.get("hz", ["10"])[0])))
            except ValueError:
                hz = 10.0
            period = 1.0 / hz
            self.connection.settimeout(2.0)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self._add_security_headers()
            self.end_headers()
            self.close_connection = True
            while not srv.shutdown_event.is_set():
                line = f"data: {json.dumps(srv.backend.get_state(), ensure_ascii=True, allow_nan=False)}\n\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
                if self._wait_frame_period(srv, period):
                    return
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            return
        finally:
            srv._stream_sem.release()

    def _wait_frame_period(self, srv: DexhandHTTPServer, period: float) -> bool:
        """Sleep one streaming period in short slices. Returns True when the peer hung up or the server is stopping.

        A stream client that goes away must not keep its ordinary connection slot until the next frame is
        due: at hz=1 that is a whole second in which the pool looks saturated and the E-stop fast-lane
        carries traffic it should not have to. Poll the socket instead of sleeping through the period.
        """
        slice_s = min(period, 0.05)
        waited = 0.0
        while waited < period:
            if srv.shutdown_event.is_set():
                return True
            slice_s = min(slice_s, period - waited)
            try:
                readable, _, _ = select.select([self.connection], [], [], slice_s)
            except (OSError, ValueError):
                return True
            if readable:
                try:
                    if self.connection.recv(1, socket.MSG_PEEK) == b"":
                        return True
                except (TimeoutError, OSError):
                    return True
            waited += slice_s
        return srv.shutdown_event.is_set()



def create_dexhand_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8877,
    backend: str = "loopback",
    iface: str = "vcan0",
    node_id: int = 1,
    read_only: Optional[bool] = None,
    max_current_ma: int = 2200,
    max_temp_c: float = 75.0,
    auth_token: Optional[str] = None,
    max_connections: int = MAX_CONCURRENT_CONNECTIONS,
) -> DexhandHTTPServer:
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError(f"port must be an integer in [0, 65535], got {port!r}")
    canon_host = _canonicalize_ipv4_loopback_host(host)
    resolved_tok = auth_token.strip() if isinstance(auth_token, str) and auth_token.strip() else None
    if backend.strip().lower() == "socketcan" and not resolved_tok:
        resolved_tok = secrets.token_urlsafe(24)

    be = create_hand_backend(
        backend=backend,
        iface=iface,
        node_id=node_id,
        read_only=read_only,
        max_current_ma=max_current_ma,
        max_temp_c=max_temp_c,
    )
    be.start()
    try:
        return DexhandHTTPServer((canon_host, port), be, auth_token=resolved_tok, max_connections=max_connections)
    except BaseException:
        # Rollback resource startup WITHOUT transmitting CAN safe-open commands
        be.stop(send_safe_open=False)
        raise
