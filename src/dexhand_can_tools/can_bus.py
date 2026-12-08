"""Pluggable CAN 2.0 dexterous hand backends: zero-dep loopback bus simulator & real Linux SocketCAN (can0/vcan0)."""

from __future__ import annotations

import collections
import math
import re
import select
import socket
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

from .protocol import (
    SOCKETCAN_FRAME_SIZE,
    TELEMETRY_BASE_CAN_ID,
    CanFrame,
    FingerCommand,
    HandTelemetry,
    decode_finger_command,
    decode_hand_telemetry,
    encode_finger_command,
    encode_hand_telemetry,
    pack_socketcan_frame,
    unpack_socketcan_frame,
)

FINGER_NAMES: Tuple[str, ...] = (
    "thumb_flex",
    "thumb_abduct",
    "index",
    "middle",
    "ring",
    "pinky",
)

# 6-DOF grasp presets in millidegrees (0..90000 mdeg = 0..90 deg)
GRASP_PRESETS: Dict[str, Tuple[int, int, int, int, int, int]] = {
    "open": (0, 0, 0, 0, 0, 0),
    "pinch": (52000, 38000, 56000, 12000, 8000, 8000),
    "power_grasp": (68000, 42000, 76000, 78000, 76000, 72000),
    "point": (62000, 28000, 0, 78000, 76000, 74000),
    "tripod": (56000, 40000, 58000, 58000, 18000, 14000),
}

IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")
DEFAULT_SAFE_CURRENT_MA = 2200
HARD_MAX_CURRENT_MA = 2700  # 0.90x of 3000 mA protocol ceiling
MAX_TEMP_C_FAULT = 75.0


def _validate_angle_deg(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"Parameter '{name}' must be a finite number in [0, 90], got {val!r}")
    f = float(val)
    if f < 0.0 or f > 90.0:
        raise ValueError(f"Parameter '{name}'={f} outside allowed range [0, 90] deg")
    # Quantize to 2-mdeg protocol resolution (even integer in 0..90000)
    mdeg = int(round(f * 1000.0))
    return min(90000, max(0, (mdeg // 2) * 2))


def _validate_current_ma(val: Any, hard_cap: int = HARD_MAX_CURRENT_MA) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"Parameter 'max_current_ma' must be finite, got {val!r}")
    ma = int(round(float(val)))
    if ma < 0 or ma > 3000:
        raise ValueError(f"Parameter 'max_current_ma'={ma} outside protocol range [0, 3000]")
    return min(ma, hard_cap)


class CanHandBackend:
    """Common thread-safe interface for loopback and Linux SocketCAN dexterous hand backends."""

    backend_name: str = "base"

    def __init__(
        self,
        *,
        iface: str = "vcan0",
        node_id: int = 1,
        read_only: bool = False,
        max_current_ma: int = DEFAULT_SAFE_CURRENT_MA,
        max_temp_c: float = MAX_TEMP_C_FAULT,
    ) -> None:
        if not IFACE_RE.match(iface):
            raise ValueError(f"Invalid CAN interface name: {iface!r}")
        if isinstance(node_id, bool) or not isinstance(node_id, int) or not (0 <= node_id <= 15):
            raise ValueError(f"node_id must be an integer in [0, 15], got {node_id!r}")
        if not isinstance(read_only, bool):
            raise ValueError("read_only must be a strict boolean")
        self.iface = iface
        self.node_id = node_id
        self.read_only = read_only
        self.max_current_ma = _validate_current_ma(max_current_ma)
        if isinstance(max_temp_c, bool) or not isinstance(max_temp_c, (int, float)) or not math.isfinite(float(max_temp_c)) or float(max_temp_c) <= 0.0:
            raise ValueError("max_temp_c must be finite and positive")
        self.max_temp_c = float(max_temp_c)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._started_mono = time.monotonic()
        self._started_wall = time.time()
        self.estop_latched: bool = False
        self.estop_event_id: int = 0
        self.tx_count: int = 0
        self.rx_count: int = 0
        self.crc_error_count: int = 0
        self.dropped_frame_count: int = 0
        self._frames: Deque[Dict[str, Any]] = collections.deque(maxlen=200)
        self._tx_seq: int = 0

    def _next_tx_seq_locked(self) -> int:
        seq = self._tx_seq
        self._tx_seq = (self._tx_seq + 1) & 0xFF
        return seq

    def _record_frame_locked(self, direction: str, frame: CanFrame, *, summary: str, crc_ok: bool = True) -> None:
        ts_wall = round(time.time(), 6)
        self._frames.append(
            {
                "ts": ts_wall,
                "iface": self.iface,
                "dir": direction,
                "id_hex": f"0x{frame.arbitration_id:03X}",
                "dlc": frame.dlc,
                "data_hex": frame.data.hex().upper(),
                "candump": f"({ts_wall:.6f}) {self.iface} {frame.to_candump_payload()}",
                "crc_ok": crc_ok,
                "summary": summary,
            }
        )

    def get_frames(self, limit: int = 60) -> List[Dict[str, Any]]:
        n = max(1, min(200, int(limit)))
        with self._lock:
            return list(self._frames)[-n:]

    def export_candump(self, limit: int = 200) -> str:
        frames = self.get_frames(limit=limit)
        lines = [f"# dexhand-can-protocol-tools v2.1.0 capture ({self.backend_name} {self.iface} node={self.node_id})"]
        lines.extend(f["candump"] for f in frames)
        return "\n".join(lines) + "\n"

    def start(self) -> None:
        raise NotImplementedError

    def stop(self, *, send_safe_open: Optional[bool] = None) -> None:
        self._stop_event.set()

    def get_health(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "backend": self.backend_name,
                "iface": self.iface,
                "node_id": self.node_id,
                "read_only": self.read_only,
                "estop_latched": self.estop_latched,
                "estop_event_id": self.estop_event_id,
                "max_current_ma": self.max_current_ma,
                "max_temp_c": self.max_temp_c,
                "uptime_s": round(time.monotonic() - self._started_mono, 2),
            }

    def get_state(self) -> Dict[str, Any]:
        raise NotImplementedError

    def cmd_fingers(self, targets_mdeg: Sequence[Optional[int]], max_current_ma: Optional[int] = None) -> Dict[str, Any]:
        raise NotImplementedError

    def cmd_preset(self, preset_name: str, max_current_ma: Optional[int] = None) -> Dict[str, Any]:
        key = preset_name.strip().lower()
        if key not in GRASP_PRESETS:
            raise ValueError(f"Unknown grasp preset '{preset_name}'; expected one of {sorted(GRASP_PRESETS)}")
        return self.cmd_fingers(GRASP_PRESETS[key], max_current_ma=max_current_ma)

    def cmd_estop(self) -> Dict[str, Any]:
        raise NotImplementedError

    def cmd_clear_estop(
        self,
        *,
        operator_confirmed: bool,
        fault_cleared: bool,
        estop_event_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError


class LoopbackCanHandBackend(CanHandBackend):
    """Zero-dependency 50 Hz in-process CAN 2.0 loopback bus & 6-DOF dexterous hand actuator simulator."""

    backend_name = "loopback"

    def __init__(
        self,
        *,
        iface: str = "vcan0",
        node_id: int = 1,
        read_only: bool = False,
        max_current_ma: int = DEFAULT_SAFE_CURRENT_MA,
        max_temp_c: float = MAX_TEMP_C_FAULT,
        sim_hz: float = 50.0,
    ) -> None:
        super().__init__(
            iface=iface,
            node_id=node_id,
            read_only=read_only,
            max_current_ma=max_current_ma,
            max_temp_c=max_temp_c,
        )
        self._sim_hz = max(10.0, min(100.0, float(sim_hz)))
        self._thread: Optional[threading.Thread] = None
        self._shutting_down = False
        self._mode = "active"
        self._active_preset = "open"
        self._pos_mdeg: List[float] = [0.0] * 6
        self._target_mdeg: List[int] = [0] * 6
        self._cmd_current_cap_ma: List[int] = [self.max_current_ma] * 6
        self._current_ma: List[float] = [120.0] * 6
        self._temp_c: List[float] = [31.0] * 6
        self._fault_codes: List[str] = []
        self._rx_seq: int = 0
        self._round_robin_finger: int = 0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._shutting_down = False
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name=f"dexhand-loopback-{self.node_id}", daemon=True)
            self._thread.start()

    def stop(self, *, send_safe_open: Optional[bool] = None) -> None:
        with self._lock:
            self._shutting_down = True
        self._stop_event.set()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=2.0)

    def _loop(self) -> None:
        dt_target = 1.0 / self._sim_hz
        last = time.monotonic()
        while not self._stop_event.is_set():
            self._stop_event.wait(dt_target)
            now = time.monotonic()
            dt = min(0.1, max(0.002, now - last))
            last = now
            with self._lock:
                self._step_locked(dt)

    def _step_locked(self, dt: float) -> None:
        for i in range(6):
            target = 0 if self.estop_latched else self._target_mdeg[i]
            err = target - self._pos_mdeg[i]
            max_step = 110000.0 * dt  # 110 deg/s smooth actuator speed
            step = max(-max_step, min(max_step, err))
            self._pos_mdeg[i] = max(0.0, min(90000.0, self._pos_mdeg[i] + step))

            # Realistic actuator current (mA): holding + motion load, zeroed on estop
            if self.estop_latched:
                desired_cur = 0.0
            else:
                holding = 120.0 + 0.006 * self._pos_mdeg[i]
                motion = 0.045 * abs(err)
                desired_cur = min(float(self._cmd_current_cap_ma[i]), holding + motion)
            self._current_ma[i] += (desired_cur - self._current_ma[i]) * min(1.0, 12.0 * dt)

            # Realistic thermal model
            heat = 0.0000018 * (self._current_ma[i] ** 2)
            cool = 0.08 * (self._temp_c[i] - 30.0)
            self._temp_c[i] = max(25.0, min(110.0, self._temp_c[i] + (heat - cool) * dt))

        # Emit one real CRC-8 encoded SocketCAN binary telemetry frame per tick (round-robin across 6 fingers)
        fidx = self._round_robin_finger
        self._round_robin_finger = (self._round_robin_finger + 1) % 6
        tel = HandTelemetry(
            node_id=self.node_id,
            finger_index=fidx,
            position_mdeg=int(round(self._pos_mdeg[fidx] / 2.0)) * 2,
            current_ma=int(round(self._current_ma[fidx])),
            temp_c=int(round(self._temp_c[fidx])),
            seq=self._rx_seq,
        )
        self._rx_seq = (self._rx_seq + 1) & 0xFF
        wire = pack_socketcan_frame(encode_hand_telemetry(tel))
        rx_frame = unpack_socketcan_frame(wire)
        dec = decode_hand_telemetry(rx_frame)
        self.rx_count += 1
        self._record_frame_locked(
            "RX",
            rx_frame,
            summary=f"tel {FINGER_NAMES[dec.finger_index]} pos={dec.position_mdeg/1000:.1f}deg cur={dec.current_ma}mA T={dec.temp_c}C",
        )

    def _transmit_command_locked(self, fidx: int, target_mdeg: int, cur_ma: int) -> None:
        seq = self._next_tx_seq_locked()
        cmd = FingerCommand(
            node_id=self.node_id,
            finger_index=fidx,
            target_pos_mdeg=target_mdeg,
            max_current_ma=cur_ma,
            seq=seq,
        )
        # Real SocketCAN binary encode -> pack -> unpack -> CRC-8 decode roundtrip
        tx_frame = encode_finger_command(cmd)
        wire = pack_socketcan_frame(tx_frame)
        rx_check = unpack_socketcan_frame(wire)
        dec = decode_finger_command(rx_check)
        self._target_mdeg[dec.finger_index] = dec.target_pos_mdeg
        self._cmd_current_cap_ma[dec.finger_index] = dec.max_current_ma
        self.tx_count += 1
        self._record_frame_locked(
            "TX",
            tx_frame,
            summary=f"cmd {FINGER_NAMES[dec.finger_index]} target={dec.target_pos_mdeg/1000:.1f}deg cap={dec.max_current_ma}mA",
        )

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            fingers = [
                {
                    "index": i,
                    "name": FINGER_NAMES[i],
                    "angle_deg": round(self._pos_mdeg[i] / 1000.0, 2),
                    "target_deg": round((0 if self.estop_latched else self._target_mdeg[i]) / 1000.0, 2),
                    "current_ma": int(round(self._current_ma[i])),
                    "temp_c": round(self._temp_c[i], 1),
                }
                for i in range(6)
            ]
            return {
                "schema": "guma_dexhand_state/2.0",
                "backend": self.backend_name,
                "iface": self.iface,
                "node_id": self.node_id,
                "read_only": self.read_only,
                "mode": "estop" if self.estop_latched else self._mode,
                "active_preset": "open" if self.estop_latched else self._active_preset,
                "estop_latched": self.estop_latched,
                "estop_event_id": self.estop_event_id,
                "telemetry_connected": True,
                "telemetry_age_ms": 0.0,
                "peak_current_ma": max(f["current_ma"] for f in fingers),
                "peak_temp_c": max(f["temp_c"] for f in fingers),
                "fault_codes": list(self._fault_codes),
                "bus_stats": {
                    "tx_frames": self.tx_count,
                    "rx_frames": self.rx_count,
                    "crc_errors": self.crc_error_count,
                    "dropped_frames": self.dropped_frame_count,
                },
                "fingers": fingers,
            }

    def cmd_fingers(self, targets_mdeg: Sequence[Optional[int]], max_current_ma: Optional[int] = None) -> Dict[str, Any]:
        if len(targets_mdeg) != 6:
            raise ValueError(f"Expected 6 finger targets, got {len(targets_mdeg)}")
        cur_cap = self.max_current_ma if max_current_ma is None else _validate_current_ma(max_current_ma, self.max_current_ma)
        with self._lock:
            if self._shutting_down:
                return {"accepted": False, "status": "BLOCKED_SHUTTING_DOWN", "estop_latched": self.estop_latched}
            if self.estop_latched:
                return {
                    "accepted": False,
                    "status": "BLOCKED_ESTOP_LATCHED",
                    "reason": "E-stop is latched; call POST /api/v1/cmd/clear_estop first.",
                    "estop_latched": True,
                    "estop_event_id": self.estop_event_id,
                }
            if self.read_only:
                return {"accepted": False, "status": "BLOCKED_READ_ONLY", "estop_latched": False}
            if max(self._temp_c) >= self.max_temp_c:
                return {"accepted": False, "status": "BLOCKED_OVER_TEMP", "estop_latched": False}

            updated: List[int] = []
            for idx, val in enumerate(targets_mdeg):
                if val is None:
                    continue
                if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > 90000:
                    raise ValueError(f"Finger {idx} target_mdeg={val!r} outside [0, 90000]")
                quant = (val // 2) * 2
                self._transmit_command_locked(idx, quant, cur_cap)
                updated.append(idx)

            # Detect if current targets match a named preset
            cur_tuple = tuple(self._target_mdeg)
            self._active_preset = next((k for k, v in GRASP_PRESETS.items() if v == cur_tuple), "custom")
            self._mode = "active"
            return {
                "accepted": True,
                "status": "FINGER_CMD_TRANSMITTED",
                "updated_fingers": updated,
                "active_preset": self._active_preset,
                "max_current_ma": cur_cap,
                "estop_latched": False,
            }

    def cmd_estop(self) -> Dict[str, Any]:
        """Unconditional safe-open E-stop — NEVER gated; immediately sends 0 mdeg / 0 mA release frames."""
        with self._lock:
            self.estop_latched = True
            self.estop_event_id += 1
            self._mode = "estop"
            self._active_preset = "open"
            for idx in range(6):
                self._transmit_command_locked(idx, 0, 0)
            return {
                "accepted": True,
                "status": "ESTOP_SAFE_OPEN_LATCHED",
                "estop_latched": True,
                "estop_event_id": self.estop_event_id,
            }

    def cmd_clear_estop(
        self,
        *,
        operator_confirmed: bool,
        fault_cleared: bool,
        estop_event_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        if operator_confirmed is not True or fault_cleared is not True:
            return {
                "accepted": False,
                "status": "REJECTED_CLEAR_PRECONDITION",
                "reason": "Both operator_confirmed=true and fault_cleared=true strict booleans are required.",
                "estop_latched": self.estop_latched,
                "estop_event_id": self.estop_event_id,
            }
        with self._lock:
            if isinstance(estop_event_id, bool) or not isinstance(estop_event_id, int) or estop_event_id != self.estop_event_id:
                return {
                    "accepted": False,
                    "status": "REJECTED_EVENT_ID_MISMATCH",
                    "reason": f"Exact current estop_event_id={self.estop_event_id} is required to clear E-stop.",
                    "estop_latched": self.estop_latched,
                    "estop_event_id": self.estop_event_id,
                }
            if max(self._temp_c) >= self.max_temp_c or self._fault_codes:
                return {
                    "accepted": False,
                    "status": "BLOCKED_ACTIVE_FAULT",
                    "estop_latched": self.estop_latched,
                    "estop_event_id": self.estop_event_id,
                }
            self.estop_latched = False
            self._mode = "active"
            return {
                "accepted": True,
                "status": "ESTOP_CLEARED",
                "estop_latched": False,
                "estop_event_id": self.estop_event_id,
            }


class SocketCanHandBackend(CanHandBackend):
    """Real Linux SocketCAN (`AF_CAN` / `SOCK_RAW` / `CAN_RAW`) backend for `can0` / `vcan0` interfaces."""

    backend_name = "socketcan"

    def __init__(
        self,
        *,
        iface: str = "can0",
        node_id: int = 1,
        read_only: bool = True,
        max_current_ma: int = DEFAULT_SAFE_CURRENT_MA,
        max_temp_c: float = MAX_TEMP_C_FAULT,
        stale_ms: float = 1500.0,
    ) -> None:
        super().__init__(
            iface=iface,
            node_id=node_id,
            read_only=read_only,
            max_current_ma=max_current_ma,
            max_temp_c=max_temp_c,
        )
        if isinstance(stale_ms, bool) or not isinstance(stale_ms, (int, float)) or not math.isfinite(stale_ms) or stale_ms <= 0.0:
            raise ValueError(f"stale_ms must be a finite positive number, got {stale_ms!r}")
        self._stale_ms = float(stale_ms)
        self._lifecycle_lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._sock: Optional[Any] = None
        self._rx_thread: Optional[threading.Thread] = None
        self._started = False
        self._shutting_down = False
        self._stop_in_progress_count = 0
        self._last_stop_tx_ok = True
        self._tx_ever_sent = False

        self._pos_mdeg: List[int] = [0] * 6
        self._target_mdeg: List[int] = [0] * 6
        self._current_ma: List[int] = [0] * 6
        self._temp_c: List[int] = [0] * 6
        self._last_rx_mono_by_finger: List[Optional[float]] = [None] * 6
        self._last_rx_seq: Optional[int] = None
        self._fault_codes: List[str] = []
        self._last_tx_error: Optional[str] = None

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._started:
                raise RuntimeError("SocketCanHandBackend is already started.")
            sock: Any = None
            try:
                af_can = getattr(socket, "AF_CAN", None)
                can_raw = getattr(socket, "CAN_RAW", None)
                if af_can is None or can_raw is None:
                    raise RuntimeError(
                        "Linux SocketCAN (`socket.AF_CAN`) is unavailable on this OS. "
                        "Use `--backend loopback` on Windows/macOS or run on Linux with `can0`/`vcan0`."
                    )
                sock = socket.socket(af_can, socket.SOCK_RAW, can_raw)
                sock.settimeout(0.2)
                sock.bind((self.iface,))
                with self._lock:
                    self._shutting_down = False
                    self._pos_mdeg = [0] * 6
                    self._target_mdeg = [0] * 6
                    self._current_ma = [0] * 6
                    self._temp_c = [0] * 6
                    self._last_rx_mono_by_finger = [None] * 6
                    self._last_rx_seq = None
                    self._tx_ever_sent = False
                self._sock = sock
                self._stop_event.clear()
                rx_th = threading.Thread(target=self._rx_loop, name=f"dexhand-socketcan-{self.iface}", daemon=True)
                self._rx_thread = rx_th
                rx_th.start()
                with self._lock:
                    self._started = True
            except BaseException:
                self._stop_event.set()
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                with self._lock:
                    self._sock = None
                    self._rx_thread = None
                    self._started = False
                raise

    def stop(self, *, send_safe_open: Optional[bool] = None) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._shutting_down = True
                should_tx_open = (
                    send_safe_open
                    if send_safe_open is not None
                    else (not self.read_only and self._tx_ever_sent)
                )
            self._stop_event.set()
            stop_tx_err: Optional[str] = None
            if should_tx_open and self._sock is not None:
                ok_open, open_errs = self._send_safe_open_all()
                if not ok_open:
                    stop_tx_err = "; ".join(open_errs) or "Safe-open transmission failed during shutdown."
                    with self._lock:
                        self._last_tx_error = stop_tx_err
            th = self._rx_thread
            if th is not None and th.is_alive():
                th.join(timeout=2.0)
            with self._tx_lock:
                if self._sock is not None:
                    try:
                        self._sock.close()
                    except OSError:
                        pass
                    self._sock = None
            with self._lock:
                self._rx_thread = None
                self._started = False
            if stop_tx_err is not None:
                raise RuntimeError(f"SocketCAN shutdown safe-open failed: {stop_tx_err}")

    def _rx_loop(self) -> None:
        while not self._stop_event.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                ready, _, _ = select.select([sock], [], [], 0.05)
                if not ready:
                    continue
                raw = sock.recv(SOCKETCAN_FRAME_SIZE)
                if len(raw) != SOCKETCAN_FRAME_SIZE:
                    continue
                frame = unpack_socketcan_frame(raw)
            except (TimeoutError, ValueError):
                continue
            except OSError:
                if self._stop_event.is_set():
                    break
                time.sleep(0.05)
                continue

            now = time.monotonic()
            with self._lock:
                if (not frame.is_extended_id) and frame.arbitration_id == (TELEMETRY_BASE_CAN_ID + self.node_id):
                    try:
                        tel = decode_hand_telemetry(frame)
                    except ValueError as exc:
                        self.crc_error_count += 1
                        self._record_frame_locked("RX", frame, summary=f"CRC/decode fault: {exc}", crc_ok=False)
                        continue
                    self.rx_count += 1
                    if self._last_rx_seq is not None and tel.seq == self._last_rx_seq:
                        self.crc_error_count += 1
                        self._record_frame_locked("RX", frame, summary=f"duplicate seq={tel.seq} ignored for freshness", crc_ok=False)
                        continue
                    if self._last_rx_seq is not None:
                        delta = (tel.seq - self._last_rx_seq) & 0xFF
                        if 1 < delta < 128:
                            self.dropped_frame_count += (delta - 1)
                    self._last_rx_seq = tel.seq
                    self._last_rx_mono_by_finger[tel.finger_index] = now
                    self._pos_mdeg[tel.finger_index] = tel.position_mdeg
                    self._current_ma[tel.finger_index] = tel.current_ma
                    self._temp_c[tel.finger_index] = tel.temp_c
                    self._record_frame_locked(
                        "RX",
                        frame,
                        summary=f"tel {FINGER_NAMES[tel.finger_index]} pos={tel.position_mdeg/1000:.1f}deg cur={tel.current_ma}mA T={tel.temp_c}C",
                    )

    def _is_channels_fresh_locked(self, now: float, channels: Sequence[int]) -> bool:
        for idx in channels:
            ts = self._last_rx_mono_by_finger[idx]
            if ts is None or ((now - ts) * 1000.0 > self._stale_ms):
                return False
        return True

    def _send_raw_frame_locked_tx(self, frame: CanFrame, summary: str) -> Tuple[bool, Optional[str]]:
        """Must be called while holding self._tx_lock."""
        wire = pack_socketcan_frame(frame)
        sock = self._sock
        if sock is None:
            return False, "SocketCAN interface is not open."
        try:
            sent = sock.send(wire)
        except OSError as exc:
            return False, f"SocketCAN send error: {exc}"
        if sent != len(wire):
            return False, f"Short SocketCAN write ({sent}/{len(wire)} bytes)."
        with self._lock:
            self._tx_ever_sent = True
            self.tx_count += 1
            self._record_frame_locked("TX", frame, summary=summary)
        return True, None

    def _send_safe_open_all(self) -> Tuple[bool, List[str]]:
        errs: List[str] = []
        with self._tx_lock:
            for idx in range(6):
                with self._lock:
                    seq = self._next_tx_seq_locked()
                frame = encode_finger_command(FingerCommand(self.node_id, idx, 0, 0, seq))
                ok, err = self._send_raw_frame_locked_tx(frame, f"ESTOP safe-open {FINGER_NAMES[idx]} 0deg 0mA")
                if not ok and err:
                    errs.append(err)
        return len(errs) == 0, errs

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            rx_times = [t for t in self._last_rx_mono_by_finger if t is not None]
            age_ms = None if not rx_times else round((now - max(rx_times)) * 1000.0, 1)
            any_fresh = any(t is not None and ((now - t) * 1000.0 <= self._stale_ms) for t in self._last_rx_mono_by_finger)
            all_fresh = self._is_channels_fresh_locked(now, range(6))
            fingers = [
                {
                    "index": i,
                    "name": FINGER_NAMES[i],
                    "angle_deg": round(self._pos_mdeg[i] / 1000.0, 2),
                    "target_deg": round((0 if self.estop_latched else self._target_mdeg[i]) / 1000.0, 2),
                    "current_ma": self._current_ma[i],
                    "temp_c": float(self._temp_c[i]),
                    "fresh": self._last_rx_mono_by_finger[i] is not None and ((now - self._last_rx_mono_by_finger[i]) * 1000.0 <= self._stale_ms),
                }
                for i in range(6)
            ]
            return {
                "schema": "guma_dexhand_state/2.0",
                "backend": self.backend_name,
                "iface": self.iface,
                "node_id": self.node_id,
                "read_only": self.read_only,
                "mode": "estop" if self.estop_latched else ("read_only" if self.read_only else "active"),
                "active_preset": "open" if self.estop_latched else "custom",
                "estop_latched": self.estop_latched,
                "estop_event_id": self.estop_event_id,
                "last_stop_tx_ok": self._last_stop_tx_ok,
                "telemetry_connected": any_fresh,
                "all_channels_fresh": all_fresh,
                "telemetry_age_ms": age_ms,
                "peak_current_ma": max(self._current_ma),
                "peak_temp_c": float(max(self._temp_c)),
                "fault_codes": list(self._fault_codes),
                "last_tx_error": self._last_tx_error,
                "bus_stats": {
                    "tx_frames": self.tx_count,
                    "rx_frames": self.rx_count,
                    "crc_errors": self.crc_error_count,
                    "dropped_frames": self.dropped_frame_count,
                },
                "fingers": fingers,
            }

    def cmd_fingers(self, targets_mdeg: Sequence[Optional[int]], max_current_ma: Optional[int] = None) -> Dict[str, Any]:
        if len(targets_mdeg) != 6:
            raise ValueError(f"Expected 6 finger targets, got {len(targets_mdeg)}")
        cur_cap = self.max_current_ma if max_current_ma is None else _validate_current_ma(max_current_ma, self.max_current_ma)
        validated: List[Tuple[int, int]] = []
        for idx, val in enumerate(targets_mdeg):
            if val is None:
                continue
            if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > 90000:
                raise ValueError(f"Finger {idx} target_mdeg={val!r} outside [0, 90000]")
            validated.append((idx, (val // 2) * 2))

        target_indices = [idx for idx, _ in validated]
        updated: List[int] = []
        # Capture E-stop generation BEFORE waiting on _tx_lock so pre-stop requests never run after stop+clear
        with self._lock:
            expected_gen = self.estop_event_id
            if self._stop_in_progress_count > 0 or self.estop_latched:
                return {"accepted": False, "status": "BLOCKED_ESTOP_LATCHED", "updated_fingers": updated, "estop_latched": True, "estop_event_id": self.estop_event_id}
        # Serialize entire TX batch under _tx_lock so sequence allocation, safety re-check, and wire order never interleave
        with self._tx_lock:
            for idx, quant in validated:
                with self._lock:
                    now = time.monotonic()
                    if self._shutting_down or not self._started:
                        return {"accepted": False, "status": "BLOCKED_NOT_RUNNING", "updated_fingers": updated, "estop_latched": self.estop_latched}
                    if self._stop_in_progress_count > 0 or self.estop_latched or self.estop_event_id != expected_gen:
                        return {"accepted": False, "status": "BLOCKED_ESTOP_LATCHED", "updated_fingers": updated, "estop_latched": True, "estop_event_id": self.estop_event_id}
                    if self.read_only:
                        return {"accepted": False, "status": "BLOCKED_READ_ONLY", "updated_fingers": updated, "reason": "SocketCAN backend defaults to read-only; pass --allow-tx to enable CAN TX.", "estop_latched": False}
                    if not self._is_channels_fresh_locked(now, target_indices):
                        return {"accepted": False, "status": "BLOCKED_STALE_TELEMETRY", "updated_fingers": updated, "reason": "Missing fresh 0x300+node telemetry on commanded finger channel(s).", "estop_latched": False}
                    if any(self._temp_c[i] >= self.max_temp_c for i in target_indices):
                        return {"accepted": False, "status": "BLOCKED_OVER_TEMP", "updated_fingers": updated, "estop_latched": False}
                    seq = self._next_tx_seq_locked()
                    frame = encode_finger_command(FingerCommand(self.node_id, idx, quant, cur_cap, seq))

                ok, err = self._send_raw_frame_locked_tx(frame, f"cmd {FINGER_NAMES[idx]} target={quant/1000:.1f}deg cap={cur_cap}mA")
                if not ok:
                    with self._lock:
                        self._last_tx_error = err
                    return {
                        "accepted": False,
                        "status": "SOCKETCAN_TX_FAILED",
                        "reason": err,
                        "updated_fingers": updated,
                        "estop_latched": self.estop_latched,
                    }
                with self._lock:
                    self._target_mdeg[idx] = quant
                updated.append(idx)

        return {"accepted": True, "status": "SOCKETCAN_TX_OK", "updated_fingers": updated, "max_current_ma": cur_cap, "estop_latched": False}

    def cmd_estop(self) -> Dict[str, Any]:
        with self._lock:
            self._stop_in_progress_count += 1
            self.estop_latched = True
            self.estop_event_id += 1
            ev_id = self.estop_event_id
            self._last_stop_tx_ok = False
        try:
            ok, errs = self._send_safe_open_all()
        finally:
            with self._lock:
                self._stop_in_progress_count = max(0, self._stop_in_progress_count - 1)
                if self.estop_event_id == ev_id:
                    self._last_stop_tx_ok = ok
        if not ok:
            with self._lock:
                self._last_tx_error = "; ".join(errs)
        return {
            "accepted": ok,
            "status": "SOCKETCAN_ESTOP_SAFE_OPEN_LATCHED" if ok else "SOCKETCAN_ESTOP_LATCHED_TX_FAILED",
            "tx_ok": ok,
            "tx_errors": errs,
            "estop_latched": True,
            "estop_event_id": ev_id,
        }

    def cmd_clear_estop(
        self,
        *,
        operator_confirmed: bool,
        fault_cleared: bool,
        estop_event_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        if operator_confirmed is not True or fault_cleared is not True:
            return {"accepted": False, "status": "REJECTED_CLEAR_PRECONDITION", "estop_latched": self.estop_latched, "estop_event_id": self.estop_event_id}
        with self._lock:
            now = time.monotonic()
            if self._stop_in_progress_count > 0:
                return {"accepted": False, "status": "BLOCKED_STOP_IN_PROGRESS", "estop_latched": self.estop_latched, "estop_event_id": self.estop_event_id}
            if not self._last_stop_tx_ok:
                return {"accepted": False, "status": "BLOCKED_LAST_STOP_TX_FAILED", "reason": "Latest safe-open CAN transmission failed; re-issue E-stop successfully before clearing.", "estop_latched": self.estop_latched, "estop_event_id": self.estop_event_id}
            if isinstance(estop_event_id, bool) or not isinstance(estop_event_id, int) or estop_event_id != self.estop_event_id:
                return {"accepted": False, "status": "REJECTED_EVENT_ID_MISMATCH", "estop_latched": self.estop_latched, "estop_event_id": self.estop_event_id}
            if not self._is_channels_fresh_locked(now, range(6)):
                return {"accepted": False, "status": "BLOCKED_STALE_TELEMETRY", "reason": "All 6 finger channels must report fresh telemetry before clearing hardware E-stop.", "estop_latched": self.estop_latched, "estop_event_id": self.estop_event_id}
            if max(self._temp_c) >= self.max_temp_c or self._fault_codes:
                return {"accepted": False, "status": "BLOCKED_ACTIVE_FAULT", "estop_latched": self.estop_latched, "estop_event_id": self.estop_event_id}
            self.estop_latched = False
            return {"accepted": True, "status": "ESTOP_CLEARED", "estop_latched": False, "estop_event_id": self.estop_event_id}


def create_hand_backend(
    *,
    backend: str = "loopback",
    iface: str = "vcan0",
    node_id: int = 1,
    read_only: Optional[bool] = None,
    max_current_ma: int = DEFAULT_SAFE_CURRENT_MA,
    max_temp_c: float = MAX_TEMP_C_FAULT,
) -> CanHandBackend:
    kind = backend.strip().lower()
    if kind == "loopback":
        return LoopbackCanHandBackend(
            iface=iface,
            node_id=node_id,
            read_only=False if read_only is None else read_only,
            max_current_ma=max_current_ma,
            max_temp_c=max_temp_c,
        )
    if kind == "socketcan":
        return SocketCanHandBackend(
            iface=iface,
            node_id=node_id,
            read_only=True if read_only is None else read_only,
            max_current_ma=max_current_ma,
            max_temp_c=max_temp_c,
        )
    raise ValueError(f"Unsupported backend '{backend}'; expected 'loopback' or 'socketcan'")
