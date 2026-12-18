<!-- JIFUBAO_TOP_DESK:START -->
> **Overseas New Unitree / Event Rental (EXW-DDP, custom quote · `400-160-6010`)**: [**Wholesale Quote**](https://www.lllrobots.com/en/wholesale-quote.html?utm_source=github&utm_medium=readme_top15&utm_campaign=dexhand-can-protocol-tools) | [**Event Rental**](https://www.lllrobots.com/en/services/robot-rental.html?utm_source=github&utm_medium=readme_top15&utm_campaign=dexhand-can-protocol-tools) *(H1-2/H2/H2-X for research & static display only; stage choreography uses G1/R1)*
> **48-Pt Inspected Used Unitree Export (`400-110-1606`)**: [**JiFuBao (`robotandpet.com`)**](https://robotandpet.com/guides/brand-unitree.html?utm_source=github&utm_medium=readme_top15&utm_campaign=dexhand-can-protocol-tools) — live Shanghai bench-test video & battery health logs
> **Custom Enterprise Dev & Shanghai Tech Tour**: [**DexHand Manipulation, Lab Experiments & DAQ Center**](https://www.lllrobots.com/daq.html?utm_source=github&utm_medium=readme_top15&utm_campaign=dexhand-can-protocol-tools) | [**Book Shanghai Showroom / Overseas Tech Tour**](https://www.lllrobots.com/en/shanghai-showroom.html?utm_source=github&utm_medium=readme_top15&utm_campaign=dexhand-can-protocol-tools)
<!-- JIFUBAO_TOP_DESK:END -->

<div align="center">
  <h1>DexHand CAN 2.0 &amp; SocketCAN Protocol Tools (<code>dexhand-can-protocol-tools</code>)</h1>
  <p><strong>Linux SocketCAN (<code>can0</code>/<code>vcan0</code>) &amp; zero-dependency loopback CAN 2.0A/2.0B frame codec, interactive 6-DOF browser dexterous hand testbench, and <code>candump</code> replay / over-current / dropped-frame diagnoser with per-finger channel audit and CSV/JSONL export.</strong></p>
  <p>
    <span>🌎 <strong>English</strong></span> |
    <a href="README_zh.md">🇨🇳 简体中文</a>
  </p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-2563EB?style=flat-square" alt="License MIT"></a>
    <img src="https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+">
    <img src="https://img.shields.io/badge/Protocol-CAN_2.0A%2F2.0B_%7C_SocketCAN-0F172A?style=flat-square" alt="CAN 2.0 and SocketCAN">
    <a href="https://github.com/guma-robots/guma-unitree-devkit"><img src="https://img.shields.io/badge/Toolkit-guma--unitree--devkit-16A34A?style=flat-square" alt="GUMA Unitree Toolkit"></a>
  </p>
  <p>
    <img src="https://www.lllrobots.com/assets/github-media/quickstart_terminal_preview.png" width="88%" alt="DexHand CAN 2.0 CLI Preview">
  </p>
</div>


<!-- R46_2026_VISUAL_HERO:START -->
<div align="center">
  <table>
    <tr>
      <td width="50%" align="center"><img src="https://www.lllrobots.com/assets/media/real_20261218_g1_box_carry.webp" alt="Unitree G1 manipulation and dexterous hand workflow 2026"><br><sub><strong>2026 Real Hardware Field Clip</strong> · <a href="https://www.lllrobots.com/studio-demo/?utm_source=github&utm_medium=readme_r46&utm_campaign=dexhand-can-protocol-tools">Robots Studio Sandbox</a></sub></td>
      <td width="50%" align="center"><img src="https://www.lllrobots.com/assets/media/real_20261218_illumina_ciie_show.webp" alt="Unitree commercial exhibition fleet hardware 2026"><br><sub><strong>Live Fleet &amp; 48-Pt Used Check</strong> · <a href="https://robotandpet.com/en/guides/48-point-video-inspection.html?utm_source=github&utm_medium=readme_r46&utm_campaign=dexhand-can-protocol-tools">JiFuBao 48-Pt Audit</a></sub></td>
    </tr>
  </table>
  <p><strong>30-Second Quickstart:</strong> <code>pip install --no-deps git+https://github.com/guma-robots/dexhand-can-protocol-tools.git@v2.0.0 && dexhand-can serve --backend loopback --port 8877</code></p>
  <p><a href="https://www.lllrobots.com/daq-demo/?utm_source=github&utm_medium=readme_r46&utm_campaign=dexhand-can-protocol-tools"><strong>Open DAQ Center (No Login)</strong></a> · <a href="https://www.lllrobots.com/motion-demo/?utm_source=github&utm_medium=readme_r46&utm_campaign=dexhand-can-protocol-tools"><strong>Motion Studio Demo</strong></a> · <a href="https://www.lllrobots.com/en/contact.html?utm_source=github&utm_medium=readme_r46&utm_campaign=dexhand-can-protocol-tools"><strong>GUMA Fleet Quote</strong></a> · <a href="https://robotandpet.com/en/?utm_source=github&utm_medium=readme_r46&utm_campaign=dexhand-can-protocol-tools"><strong>JiFuBao Used Catalog</strong></a></p>
</div>
<!-- R46_2026_VISUAL_HERO:END -->
## ⚡ 3-Second Quickstart (Loopback CAN Bus + Browser Hand Testbench)

Pure Python `3.10+` standard library (`dependencies = []`, zero Node/React build step):

```bash
pip install --no-deps git+https://github.com/guma-robots/dexhand-can-protocol-tools.git@v2.0.0
dexhand-can serve --backend loopback --port 8877
```

Open **`http://127.0.0.1:8877`** in your browser for the interactive 6-DOF dexterous hand canvas, per-finger angle sliders, 5 grasp presets (`open`, `pinch`, `power_grasp`, `point`, `tripod`), live raw CAN 2.0 hex frame monitor (`CRC-8` verified), downloadable `candump.log`, and one-key `Space` E-stop safe-open release — or drive it via REST/SSE:

```bash
# Trigger a grasp preset (encodes 6 CRC-8 SocketCAN frames with 0.90x current cap)
curl -s -X POST http://127.0.0.1:8877/api/v1/cmd/preset \
  -H "Content-Type: application/json" \
  -d '{"preset": "pinch", "max_current_ma": 1500}'

# Command individual or all 6 finger angles (0..90 deg)
curl -s -X POST http://127.0.0.1:8877/api/v1/cmd/fingers \
  -H "Content-Type: application/json" \
  -d '{"finger_index": 2, "angle_deg": 65.0, "max_current_ma": 1400}'

# Unconditional safe-open E-stop (header-time dispatch, zero-torque 0 deg / 0 mA release)
curl -s -X POST http://127.0.0.1:8877/api/v1/cmd/estop

# Download live SocketCAN candump capture & run drop/over-current/CRC diagnostics
curl -s "http://127.0.0.1:8877/api/v1/frames?format=candump&limit=100" -o live_capture.log
dexhand-can replay --dump live_capture.log --strict
```

## 🔌 Real Linux SocketCAN (`can0` / `vcan0`)

On Linux with native `socket.AF_CAN` (`vcan0` virtual bus or physical USB-CAN / `can0`), the local HTTP testbench binds strictly to IPv4 loopback (`127.0.0.1`, canonicalizing `localhost` -> `127.0.0.1`; use `ssh -L 8877:127.0.0.1:8877` or a TLS reverse proxy for remote access) and starts in **read-only monitoring mode** by default. The browser shell (`/`) and minimal bootstrap probe (`/api/v1/health`, returning version/backend/mode/estop status) remain accessible for UI boot, while `/api/v1/state`, `/api/v1/frames`, `/api/v1/events` (SSE), and all `/api/v1/cmd/*` routes enforce **`Authorization: Bearer` header-only authentication**:

```bash
# Optional: spin up a virtual Linux SocketCAN bus for bench testing
sudo modprobe vcan && sudo ip link add dev vcan0 type vcan && sudo ip link set up vcan0

# Default safe mode: read-only 0x300+node telemetry monitor (E-stop safe-open stays active)
dexhand-can serve --backend socketcan --iface vcan0 --node-id 1 --port 8877

# Explicitly allow CAN TX commands to hardware actuators:
dexhand-can serve --backend socketcan --iface can0 --node-id 1 --allow-tx --max-current-ma 2000
```

## 🛠️ Offline `candump` Replay, Drop Detection &amp; Diagnostics

```bash
dexhand-can roundtrip-demo
dexhand-can diagnose --dump examples/synthetic_hand_candump.log --check-drops --strict
dexhand-can replay --dump examples/synthetic_hand_candump.log --strict

# Run full unit + SocketCAN struct + localhost HTTP/SSE E2E test suite
python3 -IB -m unittest discover -s tests -v
```

### Per-finger channel audit

`0x300+node` telemetry is one frame per finger, so a node-level heartbeat check sees a hand that keeps
reporting five fingers as perfectly healthy even when one channel has died. `--check-stalls` audits every
`(iface, node, finger)` stream on its own and reports a channel that goes silent inside the capture
(`FINGER_HEARTBEAT_GAP`) or one that is already silent when the capture ends (`FINGER_SILENT_AT_END`).
The window defaults to `6 x --max-gap-ms`, one full round-robin cycle, so a healthy node is never flagged:

```bash
dexhand-can diagnose --dump live_capture.log --check-stalls --strict
dexhand-can diagnose --dump live_capture.log --check-stalls --max-finger-gap-ms 250
```

Every report also carries a `streams` table (frame count, first/last millisecond, worst gap, last angle,
current, temperature and sequence per channel) plus `capture_duration_ms` and `fault_code_counts`, so a
long capture can be read without scrolling through every frame. `replay` runs the same audit and exposes it
under `diagnostics`.

### CSV / JSONL export

```bash
dexhand-can export --dump live_capture.log --out capture.csv
dexhand-can export --dump live_capture.log --format jsonl --out capture.jsonl
```

CSV output is `#`-commented, uses LF line endings, and `t_ms` is relative to the capture's first frame, so
`pandas.read_csv("capture.csv", comment="#")` reads it directly. The header's `skipped_lines` and
`undecodable_frames` counts say exactly what did not become a row instead of dropping it silently.

### Timeline length

`replay` returns at most 500 timeline entries by default and never pretends otherwise: `events_decoded`,
`events_returned`, `events_omitted` and `timeline_truncated` are in the report. Use `--max-events N` or
`--all-events` when a full capture is what you want.


## ⚠️ Hardware Safety Note

- Protocol layout (`0x200+node` command, `0x300+node` telemetry, SMBus CRC-8 `0x07`, 16-byte Linux `struct can_frame`) and current caps (`<= 2700 mA`) are open reference defaults. Always verify vendor CAN IDs, torque/current limits, and wired E-stop cutoffs before passing `--backend socketcan --allow-tx` to physical dexterous hands.

## License &amp; Maintainer

Released under the [MIT License](LICENSE) (see [COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md)). Maintained by [GUMA Robots](https://www.lllrobots.com/en/opensource-hub.html) (`上海鼓马机器人有限公司`).

<!-- GUMA-DOCS-CROSSLINK:BEGIN -->
## Field Troubleshooting & Open-Source Companion Docs

- **G1 EDU SDK2 DDS Timeout & Silent `rt/lowstate` Fixes**: https://guma-robots.github.io/docs/g1-edu-sdk2-dds-timeout/
- **Go2 Wi-Fi/AP vs Wired Ethernet SDK2 Routing Conflicts**: https://guma-robots.github.io/docs/go2-wifi-ap-vs-ethernet-sdk2/
- **ROS 2 & CycloneDDS 6-Trap Error Reference**: https://guma-robots.github.io/docs/cyclonedds-errors/
- **48-Point Pre-Owned Unitree Inspection (`NJ-01..NJ-48`)**: https://guma-robots.github.io/docs/48-point-used-inspection/
- **Interactive Developer Hub**: https://guma-robots.github.io/
- **Hugging Face Sim2Real Preflight Bench**: https://huggingface.co/datasets/zbr/unitree-sim2real-preflight-bench
- **Hardware Quote / Lab Support**: https://www.lllrobots.com/en/contact.html?utm_source=github&utm_medium=readme_crosslink&utm_campaign=dexhand-can-protocol-tools
<!-- GUMA-DOCS-CROSSLINK:END -->
