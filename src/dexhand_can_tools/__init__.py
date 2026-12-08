"""Linux SocketCAN, loopback CAN 2.0 codec, interactive dexterous hand testbench, and candump diagnostic toolkit."""

from .can_bus import (
    FINGER_NAMES,
    GRASP_PRESETS,
    CanHandBackend,
    LoopbackCanHandBackend,
    SocketCanHandBackend,
    create_hand_backend,
)
from .candump_diag import diagnose_candump_lines, parse_candump_line, replay_candump_lines
from .protocol import (
    CAN_EFF_FLAG,
    CAN_ERR_FLAG,
    CAN_RTR_FLAG,
    CMD_BASE_CAN_ID,
    SOCKETCAN_FRAME_FMT,
    SOCKETCAN_FRAME_SIZE,
    TELEMETRY_BASE_CAN_ID,
    CanFrame,
    FingerCommand,
    HandTelemetry,
    crc8_smbus,
    decode_finger_command,
    decode_hand_telemetry,
    encode_finger_command,
    encode_hand_telemetry,
    pack_socketcan_frame,
    unpack_socketcan_frame,
)
from .server import DexhandHTTPServer, create_dexhand_server

__version__ = "2.1.0"

__all__ = [
    "__version__",
    "CMD_BASE_CAN_ID",
    "TELEMETRY_BASE_CAN_ID",
    "CAN_EFF_FLAG",
    "CAN_RTR_FLAG",
    "CAN_ERR_FLAG",
    "SOCKETCAN_FRAME_FMT",
    "SOCKETCAN_FRAME_SIZE",
    "CanFrame",
    "FingerCommand",
    "HandTelemetry",
    "crc8_smbus",
    "encode_finger_command",
    "decode_finger_command",
    "encode_hand_telemetry",
    "decode_hand_telemetry",
    "pack_socketcan_frame",
    "unpack_socketcan_frame",
    "parse_candump_line",
    "diagnose_candump_lines",
    "replay_candump_lines",
    "FINGER_NAMES",
    "GRASP_PRESETS",
    "CanHandBackend",
    "LoopbackCanHandBackend",
    "SocketCanHandBackend",
    "create_hand_backend",
    "DexhandHTTPServer",
    "create_dexhand_server",
]
