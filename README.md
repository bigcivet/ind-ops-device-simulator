# Industrial Device Simulator Studio (`ind-ops-device-simulator`)

面向 [`ind-ops-mas`](https://github.com/bigcivet/ind-ops-mas) 工业运维多智能体平台的独立 **HTTP / MQTT 双协议模拟设备集与 Web 控制台**。  
开箱即用、零前端构建依赖，采用与 `ind-ops-mas` 视觉同源的 **Claude 暖米色编辑风 / 暖炭深色双主题**（默认暖米色纸质底色、衬线标题、陶土橙主强调、等宽遥测数字防抖与纯线框单色图标），支持随时在 Web 控制台启停设备、切换协议、快捷配对、注入 10 种人为工业故障与手动覆盖任意指标。

---

## 核心特性

1. **原生对齐 `ind-ops-mas` 协议契约**
   - **HTTP Push**：`POST /api/ingest/http/{device_id}`，自动携带 `X-Device-Token` Header 与 JSON 载荷（核心 4 指标 `temperature` / `vibration` / `current` / `rpm` + `timestamp` + `status_hint` + 双轨专属扩展指标 `extra`），强制仅允许 `http://` / `https://` 且 `follow_redirects=False` 防 Token 跨跳泄露。
   - **MQTT Publish**：兼容 `ind-ops-mas` 默认 4 段式主题 `factory/{line_id}/{device_id}/telemetry`、标准 5 段式主题 `factory/{line_id}/device/{device_id}/telemetry` 与自定义主题；载荷严格符合 `TelemetryPayload`（`device_id`、`line_id`、`ts`、核心 4 指标、`health_score`、`is_anomaly`、`extra`），支持 QoS 0/1/2、`retain`、TLS、用户名/密码与断线重连。
   - **双轨设备物模型**：预置 5 台典型工业设备模板（均默认处于**停止**态，便于先在运维平台手动建设备并配对后启动）：
     - 五轴 CNC 加工中心（`cnc_machine`，HTTP）：`spindle_load`、`coolant_temp`、`coolant_flow`、`torque`
     - 离心空气压缩机（`air_compressor`，MQTT）：`air_pressure`、`oil_temp`、`noise`、`load_rate`
     - 重型液压冲压机（`hydraulic_pump`，HTTP）：`hydraulic_pressure`、`oil_pressure`、`oil_temp`、`oil_level`
     - 变频冷却水泵（`hydraulic_pump`，MQTT）：`flow_rate`、`pressure`、`frequency`、`active_power`
     - 高精度主轴电机（`induction_motor`，HTTP）：`bearing_temp`、`voltage`、`frequency`、`power`

2. **快捷配对（Quick Pair）与设备集管理**
   - 直接粘贴从 `ind-ops-mas` 复制的连接凭证 JSON、`curl` 示例、Python 代码片段、`mosquitto_pub` 命令或 `URL + X-Device-Token`，自动解析并填充目标设备 ID、产线、协议、端点与密钥。
   - 支持新增、编辑、克隆、删除、恢复默认模板集、导出/导入脱敏模板 JSON、单台「启动 / 停止 / 单帧发送」与「全部启动 / 全部停止 / 全部恢复正常」。

3. **10 种人为故障注入与精细操控**
   - `normal`：正常稳态运行
   - `overheat_ramp`：过温缓升 / 冷却失效
   - `overheat_spike`：瞬时高温骤升
   - `high_vibration`：轴承强振 / 动平衡失调
   - `overcurrent`：电机过流 / 机械卡阻过载
   - `pressure_drop`：液压/油压/气压骤降 / 泄漏
   - `sensor_drift`：传感器漂移 / 数值定值冻结（`drift` / `freeze` 可切换）
   - `packet_loss`：间歇丢包 / 通信抖动（可配丢包率 `5% ~ 95%`）
   - `offline`：设备离线断连：
     - **MQTT 设备**：向对应状态主题（`factory/{line_id}/{device_id}/status` 或标准 5 段式 `factory/{line_id}/device/{device_id}/status`）主动发布 `DeviceStatusPayload(status="offline")` 后干净断开连接并暂停遥测，直接触发 `ind-ops-mas` 的 `comm_loss` 严重告警；恢复 `normal` 时自动补发 `status="running"` 状态报文并恢复上报。
     - **HTTP 设备**：因 `POST /api/ingest/http/{device_id}` 仅负责遥测入库，进入 `offline` 后将停止发送 HTTP 遥测心跳请求，直至恢复正常。
   - `compound_critical`：复合高危故障（高温 + 强振 + 过流联动，一键触发多智能体深度诊断与人工审批）
   - 配套支持：**严重度档位**（`warning` / `critical`）、**强度倍率**（`0.5x ~ 3.0x`）、**自动恢复定时**（秒，`0` 表示持续保持）、**手动指标覆盖**（对任意核心或专属指标设定 `fixed` 精确值或 `offset` 偏置）以及**一键恢复正常**。

4. **凭据脱敏、本机 CSRF/DNS Rebinding 防护与本地持久化**
   - 设备集持久化至 `data/device_simulator_fleet.json`（已纳入 `.gitignore`，写盘采用文件锁 + 原子替换）。
   - `http_token`、`mqtt_password` 以及所有自定义敏感 HTTP Header（如 `Authorization`、`Cookie`、`X-API-Key`、`X-*-Token` 等）绝不写入日志、错误摘要、导出模板或以明文返回至 API（仅返回掩码与配置标记）；编辑留空或未修改原掩码时自动保留原密钥，支持显式勾选清除；所有 `/api/*` 响应附带 `Cache-Control: no-store`。
   - `/api/*` 写操作默认拦截跨站请求（`Sec-Fetch-Site: cross-site` 与非同源 `Origin` 返回 `403`），监听在 loopback 地址时自动校验 `Host` 头防 DNS Rebinding（可通过环境变量 `SIM_TRUSTED_HOSTS` 追加信任主机名）。

---

## 快速启动

### 方式一：一键脚本

- **Windows (PowerShell)**：
  ```powershell
  .\scripts\start.ps1
  ```
- **Linux / macOS**：
  ```bash
  ./scripts/start.sh
  ```

### 方式二：手动安装运行

```bash
python -m venv .venv
# Windows: .\.venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 启动服务（默认监听 http://127.0.0.1:8090）
python -m device_simulator
# 或使用 console script
ind-ops-sim --host 127.0.0.1 --port 8090 --state-file data/device_simulator_fleet.json
```

支持环境变量：`SIM_HOST`、`SIM_PORT`、`SIM_STATE_FILE`。

打开浏览器访问 `http://127.0.0.1:8090` 即可进入 **Industrial Device Simulator Studio**。

---

## 与 `ind-ops-mas` 手动配对流程

1. 在 `ind-ops-mas`（本机 `http://127.0.0.1:8000` 或线上 `https://mas.aisort.cc.cd/`）的「设备接入」页面手动创建设备，关闭平台内置模拟器（`simulator_enabled = false`），复制设备接入凭证（JSON / `curl` / `mosquitto_pub` 均可）。
2. 在本控制台点击某台预设设备的 **「配对/编辑」**（或点击「新增模拟设备」），将凭证粘贴到顶部的 **「快捷配对 (Quick Pair)」** 输入框并点击 **「一键解析填充」**，保存即可。
3. 点击 **「单帧」** 验证首帧返回 `HTTP 200 OK` 或 `MQTT PUB`，确认无误后点击 **「启动」** 持续模拟。
4. 点击 **「故障注入」** 随时切换 `overheat_spike`、`high_vibration`、`compound_critical`、`offline` 等故障场景，在 `ind-ops-mas` 中实时观察告警触发与多智能体协同诊断。

---

## 开发与测试

```bash
ruff check .
pytest -v
```

## License

[MIT](./LICENSE)
