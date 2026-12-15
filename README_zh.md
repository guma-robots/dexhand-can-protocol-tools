<div align="center">
  <h1>灵巧手 CAN 2.0 与 SocketCAN 协议工具箱（<code>dexhand-can-protocol-tools</code>）</h1>
  <p><strong>支持真实 Linux SocketCAN（<code>can0</code>/<code>vcan0</code>）与零依赖环回 CAN 2.0A/2.0B 编解码、浏览器交互式 6-DOF 灵巧手抓握测试台、以及 <code>candump</code> 回放、过流/丢帧诊断、单指通道审计与 CSV/JSONL 导出。</strong></p>
  <p>
    <a href="README.md">🌎 English</a> |
    <span>🇨🇳 <strong>简体中文</strong></span>
  </p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-2563EB?style=flat-square" alt="MIT 协议"></a>
    <img src="https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+">
    <img src="https://img.shields.io/badge/Protocol-CAN_2.0A%2F2.0B_%7C_SocketCAN-0F172A?style=flat-square" alt="CAN 2.0 与 SocketCAN">
    <a href="https://github.com/guma-robots/guma-unitree-devkit"><img src="https://img.shields.io/badge/Toolkit-guma--unitree--devkit-16A34A?style=flat-square" alt="GUMA Unitree Toolkit"></a>
  </p>
  <p>
    <img src="https://www.lllrobots.com/assets/github-media/quickstart_terminal_preview.png" width="88%" alt="DexHand CAN 2.0 终端预览">
  </p>
</div>

## ⚡ 3 秒极速运行（环回 CAN 总线 + 浏览器灵巧手测试台）

纯 Python `3.10+` 标准库零重依赖（`dependencies = []`，无需 Node / React 编译）：

```bash
pip install --no-deps git+https://github.com/guma-robots/dexhand-can-protocol-tools.git@v2.0.0
dexhand-can serve --backend loopback --port 8877
```

浏览器打开 **`http://127.0.0.1:8877`** 即可交互拖动 6 路手指角度、一键切换 5 种抓握预设（`open` / `pinch` / `power_grasp` / `point` / `tripod`）、实时查看 CRC-8 校验后的原始 CAN 2.0 十六进制报文、导出 `candump.log` 并用空格键触发无条件安全张开急停：

```bash
# 下发抓握预设（按 0.90x 电流上限编码 6 帧 SocketCAN 报文）
curl -s -X POST http://127.0.0.1:8877/api/v1/cmd/preset \
  -H "Content-Type: application/json" \
  -d '{"preset": "pinch", "max_current_ma": 1500}'

# 无条件急停安全张开（收到请求头即刻发送 0° / 0 mA 释放帧）
curl -s -X POST http://127.0.0.1:8877/api/v1/cmd/estop

# 导出实时 candump 日志并回放诊断丢帧、过流与过温
curl -s "http://127.0.0.1:8877/api/v1/frames?format=candump&limit=100" -o live_capture.log
dexhand-can replay --dump live_capture.log --strict
```

## 🔌 真实 Linux SocketCAN（`can0` / `vcan0`）

在具备原生 `socket.AF_CAN` 的 Linux 主机上，本地 HTTP 测试台默认仅绑定 IPv4 回环地址（`127.0.0.1`，`localhost` 自动规范化为 `127.0.0.1`；远程访问请使用 `ssh -L 8877:127.0.0.1:8877` 或 TLS 反向代理），并以**只读监控模式**启动。页面壳（`/`）与轻量状态探针（`/api/v1/health`，返回版本/后端/急停状态用于浏览器引导）保持可访问，所有状态/报文/SSE 流与控制路由（`/api/v1/state`、`/api/v1/frames`、`/api/v1/events`、`/api/v1/cmd/*`）均强制校验 **`Authorization: Bearer` 请求头鉴权**：

```bash
# 默认只读模式监听 0x300+node 遥测（鉴权后的安全张开急停始终生效）
dexhand-can serve --backend socketcan --iface vcan0 --node-id 1 --port 8877

# 显式开启真实 CAN TX 控制帧发送：
dexhand-can serve --backend socketcan --iface can0 --node-id 1 --allow-tx --max-current-ma 2000
```

## 🛠️ 离线 `candump` 回放与测试

```bash
dexhand-can roundtrip-demo
dexhand-can diagnose --dump examples/synthetic_hand_candump.log --check-drops --strict
dexhand-can replay --dump examples/synthetic_hand_candump.log --strict
python3 -IB -m unittest discover -s tests -v
```

### 单指通道诊断

`0x300+node` 遥测每帧只携带一路手指，因此按节点做心跳检查时，五路仍在上报的手会让整只“看起来健康”，
即使某一通道已经失效。`--check-stalls` 会按 `(iface, node, finger)` 逐通道审计：捕获过程中静默的通道报
`FINGER_HEARTBEAT_GAP`，到捕获结束时仍无上报的通道报 `FINGER_SILENT_AT_END`。默认窗口为
`6 x --max-gap-ms`（一个完整轮转周期），因此健康的轮转节点不会被误报：

```bash
dexhand-can diagnose --dump live_capture.log --check-stalls --strict
dexhand-can diagnose --dump live_capture.log --check-stalls --max-finger-gap-ms 250
```

报告中还包含 `streams` 通道表（每通道帧数、首末毫秒、最大间隔、最后角度/电流/温度/序号）、
`capture_duration_ms` 与 `fault_code_counts`，长捕获无需逐帧翻阅。`replay` 会执行同样的审计并放在
`diagnostics` 字段中。

### CSV / JSONL 导出

```bash
dexhand-can export --dump live_capture.log --out capture.csv
dexhand-can export --dump live_capture.log --format jsonl --out capture.jsonl
```

CSV 采用 `#` 注释头与 LF 换行，`t_ms` 相对首帧，可直接用
`pandas.read_csv("capture.csv", comment="#")` 读取；头部中的 `skipped_lines` 与 `undecodable_frames`
明确说明哪些行没有成为数据行，而不是悄悄丢弃。

### 时间线长度

`replay` 默认最多返回 500 条事件，并如实报告 `events_decoded` / `events_returned` / `events_omitted` /
`timeline_truncated`。需要完整时间线时使用 `--max-events N` 或 `--all-events`。


## 开源协议与维护方

本项目基于 [MIT 协议](LICENSE) 开源（详见 [COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md)），由 [上海鼓马机器人有限公司（GUMA Robots）](https://www.lllrobots.com/opensource-hub.html) 工程团队维护。
