(() => {
  "use strict";

  const state = {
    devices: [],
    summary: null,
    logs: [],
    meta: null,
    protocolFilter: "all",
    searchQuery: "",
    logDeviceFilter: "",
    logLevelFilter: "all",
    selectedPayloadTitle: "最近一帧 Payload 预览（凭据已脱敏）",
    selectedPayload: null,
    activeLogSeq: null,
    editingDevice: null,
    initialHttpHeadersText: "",
    faultDraftOverrides: {},
    selectedFaultMode: "normal",
    selectedFaultSeverity: "critical",
    selectedDriftMode: "drift",
    pollingTimer: null,
  };

  const FAULT_ORDER = [
    "normal",
    "overheat_ramp",
    "overheat_spike",
    "high_vibration",
    "overcurrent",
    "pressure_drop",
    "sensor_drift",
    "packet_loss",
    "offline",
    "compound_critical",
  ];

  const CORE_METRICS = [
    { key: "temperature", label: "温度", unit: "°C", digits: 1, thrKey: "temp_threshold" },
    { key: "vibration", label: "振动", unit: "mm/s", digits: 2, thrKey: "vibration_threshold" },
    { key: "current", label: "电流", unit: "A", digits: 1, thrKey: "current_threshold" },
    { key: "rpm", label: "转速", unit: "RPM", digits: 0, thrKey: "rpm_max_threshold" },
  ];

  // Restraint monochrome inline SVG icons (zero emoji anywhere)
  const ICONS = {
    moon: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.2 9.8A5.5 5.5 0 0 1 6.2 2.8a5.5 5.5 0 1 0 7 7Z"></path></svg>',
    sun: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="3"></circle><line x1="8" y1="1.8" x2="8" y2="3.2"></line><line x1="8" y1="12.8" x2="8" y2="14.2"></line><line x1="1.8" y1="8" x2="3.2" y2="8"></line><line x1="12.8" y1="8" x2="14.2" y2="8"></line><line x1="3.6" y1="3.6" x2="4.6" y2="4.6"></line><line x1="11.4" y1="11.4" x2="12.4" y2="12.4"></line><line x1="12.4" y1="3.6" x2="11.4" y2="4.6"></line><line x1="4.6" y1="11.4" x2="3.6" y2="12.4"></line></svg>',
    play: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polygon points="5,3.5 12.5,8 5,12.5"></polygon></svg>',
    stop: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="8" height="8" rx="1.2"></rect></svg>',
    send: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><line x1="13.5" y1="2.5" x2="7" y2="9"></line><polygon points="13.5,2.5 9.4,13.5 7,9 2.5,6.6"></polygon></svg>',
    alert: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M8 2.4 14 13H2L8 2.4Z"></path><line x1="8" y1="6.4" x2="8" y2="9.3"></line><circle cx="8" cy="11.2" r="0.5" fill="currentColor"></circle></svg>',
    edit: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M11.3 2.7a1.5 1.5 0 0 1 2.1 2.1L5.8 12.4 2.5 13.5l1.1-3.3 7.7-7.5Z"></path></svg>',
    code: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="5.5,4.5 2.5,8 5.5,11.5"></polyline><polyline points="10.5,4.5 13.5,8 10.5,11.5"></polyline></svg>',
    copy: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="5.5" y="5.5" width="8" height="8" rx="1.5"></rect><path d="M3.5 10.5H3a1.5 1.5 0 0 1-1.5-1.5V3A1.5 1.5 0 0 1 3 1.5h6A1.5 1.5 0 0 1 10.5 3v.5"></path></svg>',
    close: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><line x1="4" y1="4" x2="12" y2="12"></line><line x1="12" y1="4" x2="4" y2="12"></line></svg>',
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(message, type = "info") {
    const stack = $("toastStack");
    const el = document.createElement("div");
    el.className = `toast toast-${type}`;
    el.textContent = message;
    stack.appendChild(el);
    window.setTimeout(() => {
      el.remove();
    }, 3400);
  }

  async function api(path, options = {}) {
    const resp = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = null;
    }
    if (!resp.ok) {
      const detail =
        (data && (data.message || (typeof data.detail === "string" ? data.detail : null))) ||
        (data && Array.isArray(data.detail)
          ? data.detail.map((d) => `${(d.loc || []).join(".")}: ${d.msg}`).join("; ")
          : null) ||
        `HTTP ${resp.status}`;
      throw new Error(detail);
    }
    return data;
  }

  // ---- Theme Toggle (Default: Light Warm Parchment) ----
  function applyTheme(theme) {
    const resolved = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", resolved);
    localStorage.setItem("sim-studio-theme", resolved);
    const nextLabel = resolved === "dark" ? "切换浅色暖米色模式" : "切换暖炭深色模式";
    $("themeToggleIcon").innerHTML = resolved === "dark" ? ICONS.sun : ICONS.moon;
    $("themeToggleLabel").textContent = nextLabel;
    $("themeToggleBtn").title = nextLabel;
    $("themeToggleBtn").setAttribute("aria-label", nextLabel);
  }

  function initTheme() {
    const saved = localStorage.getItem("sim-studio-theme");
    applyTheme(saved || "light");
    $("themeToggleBtn").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme");
      applyTheme(cur === "dark" ? "light" : "dark");
    });
  }

  // ---- More Menu Dropdown ----
  function closeMoreMenu() {
    $("moreMenuPanel").classList.add("hidden");
    $("moreMenuBtn").setAttribute("aria-expanded", "false");
  }

  function toggleMoreMenu() {
    const panel = $("moreMenuPanel");
    const willOpen = panel.classList.contains("hidden");
    panel.classList.toggle("hidden", !willOpen);
    $("moreMenuBtn").setAttribute("aria-expanded", String(willOpen));
  }

  // ---- Formatting Helpers ----
  function formatTimeShort(iso) {
    if (!iso) return "--:--:--";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "--:--:--";
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  }

  function formatRemainingSeconds(recoverIso) {
    if (!recoverIso) return "";
    const diff = Math.max(0, Math.ceil((new Date(recoverIso).getTime() - Date.now()) / 1000));
    return diff > 0 ? `${diff}s 后自动恢复` : "即将自动恢复";
  }

  function stateLabel(runState) {
    const map = {
      stopped: "已停止",
      running: "运行中",
      faulted: "故障注入",
      offline: "离线断连",
      error: "传输异常",
    };
    return map[runState] || runState;
  }

  function faultMeta(mode) {
    return (
      (state.meta && state.meta.fault_modes && state.meta.fault_modes[mode]) || {
        label: mode,
        short: mode,
        description: "",
      }
    );
  }

  // ---- Render KPIs & Topbar Status ----
  function renderSummary() {
    const s = state.summary;
    if (!s) return;

    $("topRunningCount").textContent = String(s.running_devices);
    $("topFaultedCount").textContent = String(s.faulted_devices);
    $("topTotalCount").textContent = String(s.total_devices);
    const topFaultDot = $("topFaultDot");
    topFaultDot.className = `status-dot ${s.faulted_devices > 0 ? "dot-fault" : "dot-muted"}`;

    $("kpiTotal").textContent = String(s.total_devices);
    $("kpiProtocols").textContent = `HTTP ${s.http_devices} · MQTT ${s.mqtt_devices}`;

    const kpiRunning = $("kpiRunning");
    kpiRunning.textContent = String(s.running_devices);
    kpiRunning.classList.toggle("is-zero", s.running_devices === 0);

    const kpiFaulted = $("kpiFaulted");
    kpiFaulted.textContent = String(s.faulted_devices);
    kpiFaulted.classList.toggle("is-zero", s.faulted_devices === 0);

    $("kpiOffline").textContent = `离线 ${s.offline_devices} 台`;
    $("kpiSent").textContent = String(s.total_sent);

    const kpiDropFail = $("kpiDropFail");
    kpiDropFail.textContent = `${s.total_dropped} / ${s.total_failed}`;
    kpiDropFail.classList.toggle("is-fault", s.total_failed > 0);

    const anchor = $("activeFaultAnchor");
    if (s.faulted_devices > 0) {
      $("activeFaultAnchorText").textContent = `故障注入中 ${s.faulted_devices} 台`;
      anchor.classList.remove("hidden");
    } else {
      anchor.classList.add("hidden");
    }
  }

  // ---- Render Device Cards ----
  function getFilteredDevices() {
    const q = state.searchQuery.trim().toLowerCase();
    return state.devices.filter((d) => {
      if (state.protocolFilter !== "all" && d.protocol !== state.protocolFilter) return false;
      if (!q) return true;
      return (
        d.name.toLowerCase().includes(q) ||
        d.device_id.toLowerCase().includes(q) ||
        d.line_id.toLowerCase().includes(q) ||
        d.device_type.toLowerCase().includes(q)
      );
    });
  }

  function renderCoreMetricBox(device, spec) {
    const latest = device.runtime.latest_metrics || {};
    const hasVal = Object.prototype.hasOwnProperty.call(latest, spec.key);
    const val = hasVal ? Number(latest[spec.key]) : null;
    const thr = device.profile[spec.thrKey];
    const override = device.fault.metric_overrides && device.fault.metric_overrides[spec.key];

    let breachClass = "";
    let ratio = 0;
    if (val !== null) {
      if (spec.key === "rpm") {
        const minRpm = device.profile.rpm_min_threshold;
        const maxRpm = device.profile.rpm_max_threshold || Math.max(device.profile.nominal_rpm * 1.3, 1);
        ratio = Math.min(100, Math.max(0, (val / maxRpm) * 100));
        if ((minRpm && val < minRpm) || (device.profile.rpm_max_threshold && val > device.profile.rpm_max_threshold)) {
          breachClass = "breach-crit";
        }
      } else if (thr && thr > 0) {
        const r = val / thr;
        ratio = Math.min(100, Math.max(0, r * 75));
        if (r >= (spec.key === "vibration" ? 1.3 : spec.key === "current" ? 1.2 : 1.15)) {
          breachClass = "breach-crit";
        } else if (r > 1.0) {
          breachClass = "breach-warn";
        }
      }
    }

    const idleClass = !device.runtime.running && !breachClass ? "is-idle" : "";
    const thrLabel =
      spec.key === "rpm"
        ? device.profile.rpm_min_threshold
          ? `下限 ${device.profile.rpm_min_threshold}`
          : `基准 ${device.profile.nominal_rpm}`
        : `阈值 ${thr}`;

    return `
      <div class="metric-box ${breachClass} ${idleClass}">
        <div class="metric-top">
          <span>${escapeHtml(spec.label)}${override ? " · 覆盖" : ""}</span>
          <span class="metric-thr">${escapeHtml(thrLabel)}</span>
        </div>
        <div class="metric-val-row">
          <span class="metric-num">${val !== null ? val.toFixed(spec.digits) : "—"}</span>
          <span class="metric-thr">${escapeHtml(spec.unit)}</span>
        </div>
        <div class="metric-bar">
          <div class="metric-bar-fill" style="width:${ratio.toFixed(1)}%"></div>
        </div>
      </div>
    `;
  }

  function renderExtraMetrics(device) {
    const specsByKey = {};
    (device.profile.extra_metrics || []).forEach((s) => {
      specsByKey[s.key] = s;
    });
    const latestExtra = device.runtime.latest_extra_metrics || {};
    const overrides = device.fault.metric_overrides || {};
    const allKeys = Array.from(
      new Set([
        ...(device.profile.extra_metrics || []).map((s) => s.key),
        ...Object.keys(latestExtra),
      ])
    );
    if (!allKeys.length) return "";

    const chips = allKeys
      .map((key) => {
        const spec = specsByKey[key];
        const hasVal = Object.prototype.hasOwnProperty.call(latestExtra, key);
        const val = hasVal ? Number(latestExtra[key]) : null;
        const digits = spec ? spec.precision : 2;
        const unit = spec ? spec.unit : "";
        const label = spec ? spec.label : key;
        let isBreach = false;
        if (val !== null && spec) {
          if (spec.max_threshold != null && val > spec.max_threshold) isBreach = true;
          if (spec.min_threshold != null && val < spec.min_threshold) isBreach = true;
        }
        const isOv = Object.prototype.hasOwnProperty.call(overrides, key);
        return `
          <span class="extra-chip ${isBreach ? "is-breach" : ""} ${isOv ? "is-override" : ""}" title="${escapeHtml(key)}">
            <span>${escapeHtml(label)}</span>
            <strong>${val !== null ? val.toFixed(digits) : "—"}${unit ? " " + escapeHtml(unit) : ""}</strong>
          </span>
        `;
      })
      .join("");

    return `<div class="extra-chips">${chips}</div>`;
  }

  function renderDeviceCard(d) {
    const hasFault = d.fault.mode !== "normal";
    const overrideCount = Object.keys(d.fault.metric_overrides || {}).length;
    const isFaultedCard = hasFault || overrideCount > 0;
    const isCriticalFault =
      isFaultedCard &&
      (d.fault.severity === "critical" ||
        d.fault.mode === "compound_critical" ||
        d.fault.mode === "offline" ||
        d.fault.mode === "overheat_spike");
    const fm = faultMeta(d.fault.mode);

    let cardToneClass = "";
    if (isCriticalFault || d.runtime.state === "error" || d.runtime.state === "offline") {
      cardToneClass = "is-fault-crit";
    } else if (isFaultedCard) {
      cardToneClass = "is-fault-warn";
    }

    const statePillClass =
      d.runtime.state === "faulted" && isCriticalFault
        ? "state-faulted-crit"
        : `state-${d.runtime.state}`;

    const faultBanner = isFaultedCard
      ? `
        <div class="fault-banner ${isCriticalFault ? "is-critical" : ""}">
          <div class="fault-banner-info">
            <span class="fault-banner-label">${ICONS.alert}<span>${escapeHtml(hasFault ? fm.label : "手动指标覆盖")}</span></span>
            ${hasFault ? `<span class="meta-tag mono">${escapeHtml(d.fault.severity.toUpperCase())} · ${d.fault.intensity.toFixed(1)}x</span>` : ""}
            ${overrideCount ? `<span class="meta-tag mono">覆盖 ${overrideCount} 项</span>` : ""}
            ${d.fault.recover_at ? `<span class="meta-tag mono">${escapeHtml(formatRemainingSeconds(d.fault.recover_at))}</span>` : ""}
          </div>
          <button class="btn btn-ok-outline btn-xs" data-action="reset-fault" data-id="${escapeHtml(d.id)}" type="button">恢复正常</button>
        </div>
      `
      : "";

    const endpointText =
      d.protocol === "http"
        ? `POST ${d.http.ingest_url}`
        : `mqtt${d.mqtt.use_tls ? "s" : ""}://${d.mqtt.broker_host}:${d.mqtt.broker_port} · ${d.mqtt.topic} (QoS ${d.mqtt.qos})`;

    const credBadge =
      d.protocol === "http"
        ? d.http.has_http_token
          ? `<span class="cred-pill is-ok">Token ${escapeHtml(d.http.http_token_masked)}</span>`
          : `<span class="cred-pill missing">未配 Token</span>`
        : d.mqtt.has_mqtt_password
          ? `<span class="cred-pill is-ok">已配凭据</span>`
          : `<span class="cred-pill ${d.runtime.mqtt_connected ? "is-ok" : ""}">${d.runtime.mqtt_connected ? "Broker 已连" : "无密码"}</span>`;

    const latencyStr = d.runtime.last_latency_ms != null ? `${d.runtime.last_latency_ms.toFixed(1)}ms` : "—";
    const healthStr =
      d.runtime.latest_health_score != null ? `健康度 ${d.runtime.latest_health_score.toFixed(0)}` : "未采样";
    const respLine = d.runtime.last_error || d.runtime.last_response_summary || "待命：配对后点击启动或单帧发送";

    const faultBtnClass = isCriticalFault
      ? "btn btn-fault-outline btn-xs"
      : isFaultedCard
        ? "btn btn-warn-outline btn-xs"
        : "btn btn-secondary btn-xs";

    return `
      <article class="device-card ${cardToneClass}" data-sim-id="${escapeHtml(d.id)}">
        <div class="device-card-head">
          <div class="device-title-wrap">
            <h3 class="device-name" title="${escapeHtml(d.name)}">${escapeHtml(d.name)}</h3>
            <div class="device-ids">
              <span class="meta-tag mono">${escapeHtml(d.device_id)}</span>
              <span class="meta-tag mono">${escapeHtml(d.line_id)}</span>
              <span class="meta-tag">${escapeHtml(d.device_type)}</span>
              <span class="mono">${d.interval_seconds}s</span>
            </div>
          </div>
          <div class="badge-row">
            <span class="proto-badge">${escapeHtml(d.protocol.toUpperCase())}</span>
            <span class="state-pill ${escapeHtml(statePillClass)}">
              <i class="dot" aria-hidden="true"></i>${escapeHtml(stateLabel(d.runtime.state))}
            </span>
          </div>
        </div>

        ${faultBanner}

        <div class="metrics-grid">
          ${CORE_METRICS.map((spec) => renderCoreMetricBox(d, spec)).join("")}
        </div>

        ${renderExtraMetrics(d)}

        <div class="endpoint-box">
          <div class="endpoint-line">
            <span class="endpoint-url" title="${escapeHtml(endpointText)}">${escapeHtml(endpointText)}</span>
            ${credBadge}
          </div>
          <div class="stats-row">
            <span>发 ${d.runtime.sent_count} · 失 ${d.runtime.failed_count} · 丢 ${d.runtime.dropped_count}</span>
            <span>${escapeHtml(healthStr)} · ${escapeHtml(latencyStr)}</span>
          </div>
          <div class="response-line ${d.runtime.last_error ? "is-error" : ""}" title="${escapeHtml(respLine)}">
            ${escapeHtml(respLine)}
          </div>
        </div>

        <div class="card-actions">
          <div class="card-actions-main">
            ${
              d.runtime.running
                ? `<button class="btn btn-fault-outline btn-xs" data-action="stop" data-id="${escapeHtml(d.id)}" type="button">${ICONS.stop}<span>停止</span></button>`
                : `<button class="btn btn-ok-outline btn-xs" data-action="start" data-id="${escapeHtml(d.id)}" type="button">${ICONS.play}<span>启动</span></button>`
            }
            <button class="btn btn-secondary btn-xs" data-action="send-once" data-id="${escapeHtml(d.id)}" type="button">${ICONS.send}<span>单帧</span></button>
            <button class="${faultBtnClass}" data-action="fault" data-id="${escapeHtml(d.id)}" type="button">${ICONS.alert}<span>故障注入</span></button>
          </div>

          <div class="card-actions-util">
            <button class="btn btn-secondary btn-xs" data-action="edit" data-id="${escapeHtml(d.id)}" type="button" title="配对与编辑">${ICONS.edit}<span>编辑</span></button>
            <button class="btn btn-secondary btn-xs" data-action="payload" data-id="${escapeHtml(d.id)}" type="button" title="查看最近一帧 Payload">${ICONS.code}<span>载荷</span></button>
            <button class="btn btn-secondary btn-xs" data-action="clone" data-id="${escapeHtml(d.id)}" type="button" title="克隆设备">${ICONS.copy}<span>克隆</span></button>
            <button class="btn btn-secondary btn-xs btn-card-del" data-action="delete" data-id="${escapeHtml(d.id)}" type="button" title="删除设备" aria-label="删除设备">${ICONS.close}</button>
          </div>
        </div>
      </article>
    `;
  }

  function renderDevices() {
    const grid = $("deviceGrid");
    const empty = $("emptyState");
    const filtered = getFilteredDevices();
    if (!filtered.length) {
      grid.innerHTML = "";
      empty.classList.remove("hidden");
    } else {
      empty.classList.add("hidden");
      grid.innerHTML = filtered.map(renderDeviceCard).join("");
    }

    // Update log device filter dropdown while keeping selection
    const select = $("logDeviceFilter");
    const currentVal = select.value;
    const optionsHtml =
      '<option value="">全部设备</option>' +
      state.devices
        .map((d) => `<option value="${escapeHtml(d.id)}">${escapeHtml(d.name)} (${escapeHtml(d.device_id)})</option>`)
        .join("");
    if (select.innerHTML !== optionsHtml) {
      select.innerHTML = optionsHtml;
      select.value = currentVal;
    }
  }

  // ---- Render Logs Table & Payload Inspector ----
  function renderLogs() {
    const list = $("logList");
    if (!state.logs.length) {
      list.innerHTML = `<tr><td colspan="4" class="log-empty-cell">暂无上报日志，点击设备卡片的「启动」或「单帧」立即观测遥测流。</td></tr>`;
      return;
    }
    list.innerHTML = state.logs
      .map((entry) => {
        const active = state.activeLogSeq === entry.seq ? "active" : "";
        return `
          <tr class="log-row ${active}" data-log-seq="${entry.seq}">
            <td class="log-time">${escapeHtml(formatTimeShort(entry.ts))}</td>
            <td class="log-dev" title="${escapeHtml(entry.device_id)}">${escapeHtml(entry.device_id)}</td>
            <td><span class="log-badge lvl-${escapeHtml(entry.level)}">${escapeHtml(entry.level)}</span></td>
            <td class="log-summary" title="${escapeHtml(entry.summary)}">${escapeHtml(entry.summary)}</td>
          </tr>
        `;
      })
      .join("");
  }

  function showPayload(title, payload) {
    state.selectedPayloadTitle = title;
    state.selectedPayload = payload;
    $("payloadTitle").textContent = title;
    $("payloadViewer").textContent = payload
      ? JSON.stringify(payload, null, 2)
      : "// 该事件无 JSON 遥测载荷（例如设备处于离线断连或启停状态事件）";
  }

  // ---- Data Sync ----
  async function refreshAll(silent = false) {
    try {
      const qs = new URLSearchParams();
      if (state.logDeviceFilter) qs.set("sim_id", state.logDeviceFilter);
      if (state.logLevelFilter && state.logLevelFilter !== "all") qs.set("level", state.logLevelFilter);
      qs.set("limit", "100");

      const [fleetData, logData] = await Promise.all([
        api("/api/devices"),
        api(`/api/logs?${qs.toString()}`),
      ]);
      state.summary = fleetData.summary;
      state.devices = fleetData.devices;
      state.logs = logData.logs;
      renderSummary();
      renderDevices();
      renderLogs();
    } catch (err) {
      if (!silent) showToast(`同步失败：${err.message}`, "error");
    }
  }

  // ---- Modals Management ----
  function openModal(id) {
    closeMoreMenu();
    $(id).classList.remove("hidden");
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  function toggleProtocolSections(proto) {
    if (proto === "mqtt") {
      $("httpFieldsSection").classList.add("hidden");
      $("mqttFieldsSection").classList.remove("hidden");
    } else {
      $("httpFieldsSection").classList.remove("hidden");
      $("mqttFieldsSection").classList.add("hidden");
    }
  }

  function selectedFormProtocol() {
    const checked = document.querySelector('input[name="protocol"]:checked');
    return checked ? checked.value : "http";
  }

  function setFormProtocol(proto) {
    const target = document.querySelector(`input[name="protocol"][value="${proto}"]`);
    if (target) target.checked = true;
    toggleProtocolSections(proto);
  }

  function applyDeviceTypeDefaults(deviceType) {
    const profiles = state.meta && state.meta.device_type_profiles;
    const p = profiles && profiles[deviceType];
    if (!p) return;
    $("fNomTemp").value = String(p.nominal_temp);
    $("fThrTemp").value = String(p.temp_threshold);
    $("fNomVib").value = String(p.nominal_vibration);
    $("fThrVib").value = String(p.vibration_threshold);
    $("fNomCurr").value = String(p.nominal_current);
    $("fThrCurr").value = String(p.current_threshold);
    $("fNomRpm").value = String(p.nominal_rpm);
    $("fThrRpmMin").value = p.rpm_min_threshold != null ? String(p.rpm_min_threshold) : "";
    $("fExtraMetrics").value = JSON.stringify(p.extra_metrics || [], null, 2);
  }

  function openDeviceModal(device = null) {
    state.editingDevice = device;
    $("quickPairInput").value = "";
    $("quickPairFeedback").classList.add("hidden");
    $("quickPairFeedback").textContent = "";

    if (!device) {
      $("deviceModalTitle").textContent = "新增模拟设备";
      $("formSimId").value = "";
      $("fName").value = "";
      $("fDeviceId").value = "";
      $("fLineId").value = "line-a";
      $("fDeviceType").value = "cnc_machine";
      $("fInterval").value = "2.5";
      $("fDescription").value = "";
      setFormProtocol("http");
      $("fHttpUrl").value = "";
      $("fHttpToken").value = "";
      $("fHttpTokenLabel").textContent = "X-Device-Token（粘贴自 ind-ops-mas）";
      $("clearHttpTokenWrap").classList.add("hidden");
      $("fClearHttpToken").checked = false;
      $("fHttpTimeout").value = "5";
      $("fHttpHeaders").value = "";
      state.initialHttpHeadersText = "";

      $("fMqttHost").value = "127.0.0.1";
      $("fMqttPort").value = "1883";
      $("fMqttTopic").value = "";
      $("fMqttQos").value = "1";
      $("fMqttClientId").value = "";
      $("fMqttKeepalive").value = "30";
      $("fMqttUser").value = "";
      $("fMqttPass").value = "";
      $("fMqttPassLabel").textContent = "MQTT 密码（可选）";
      $("clearMqttPassWrap").classList.add("hidden");
      $("fClearMqttPass").checked = false;
      $("fMqttRetain").checked = false;
      $("fMqttTls").checked = false;
      $("fMqttTlsInsecure").checked = false;

      applyDeviceTypeDefaults($("fDeviceType").value);
    } else {
      $("deviceModalTitle").textContent = `编辑 / 配对设备：${device.name}`;
      $("formSimId").value = device.id;
      $("fName").value = device.name;
      $("fDeviceId").value = device.device_id;
      $("fLineId").value = device.line_id;
      $("fDeviceType").value = device.device_type;
      $("fInterval").value = String(device.interval_seconds);
      $("fDescription").value = device.description || "";
      setFormProtocol(device.protocol);

      $("fHttpUrl").value = device.http.ingest_url || "";
      $("fHttpToken").value = "";
      $("fHttpTokenLabel").textContent = device.http.has_http_token
        ? `X-Device-Token（已配置 ${device.http.http_token_masked}，留空保留）`
        : "X-Device-Token（未配置，可粘贴新 Token）";
      $("clearHttpTokenWrap").classList.toggle("hidden", !device.http.has_http_token);
      $("fClearHttpToken").checked = false;
      $("fHttpTimeout").value = String(device.http.timeout_seconds || 5);
      $("fHttpHeaders").value =
        device.http.headers && Object.keys(device.http.headers).length
          ? JSON.stringify(device.http.headers)
          : "";
      state.initialHttpHeadersText = $("fHttpHeaders").value.trim();

      $("fMqttHost").value = device.mqtt.broker_host || "127.0.0.1";
      $("fMqttPort").value = String(device.mqtt.broker_port || 1883);
      $("fMqttTopic").value = device.mqtt.topic || "";
      $("fMqttQos").value = String(device.mqtt.qos);
      $("fMqttClientId").value = device.mqtt.client_id || "";
      $("fMqttKeepalive").value = String(device.mqtt.keepalive || 30);
      $("fMqttUser").value = device.mqtt.username || "";
      $("fMqttPass").value = "";
      $("fMqttPassLabel").textContent = device.mqtt.has_mqtt_password
        ? "MQTT 密码（已配置，留空保留原密码）"
        : "MQTT 密码（未配置，可选）";
      $("clearMqttPassWrap").classList.toggle("hidden", !device.mqtt.has_mqtt_password);
      $("fClearMqttPass").checked = false;
      $("fMqttRetain").checked = Boolean(device.mqtt.retain);
      $("fMqttTls").checked = Boolean(device.mqtt.use_tls);
      $("fMqttTlsInsecure").checked = Boolean(device.mqtt.tls_insecure);

      $("fNomTemp").value = String(device.profile.nominal_temp);
      $("fThrTemp").value = String(device.profile.temp_threshold);
      $("fNomVib").value = String(device.profile.nominal_vibration);
      $("fThrVib").value = String(device.profile.vibration_threshold);
      $("fNomCurr").value = String(device.profile.nominal_current);
      $("fThrCurr").value = String(device.profile.current_threshold);
      $("fNomRpm").value = String(device.profile.nominal_rpm);
      $("fThrRpmMin").value =
        device.profile.rpm_min_threshold != null ? String(device.profile.rpm_min_threshold) : "";
      $("fExtraMetrics").value = JSON.stringify(device.profile.extra_metrics || [], null, 2);
    }
    openModal("deviceModal");
  }

  async function handleQuickPair() {
    const raw = $("quickPairInput").value.trim();
    if (!raw) {
      showToast("请先粘贴从 ind-ops-mas 复制的连接信息", "error");
      return;
    }
    try {
      const res = await api("/api/quick-pair/parse", {
        method: "POST",
        body: JSON.stringify({ raw_text: raw }),
      });
      if (res.protocol) setFormProtocol(res.protocol);
      if (res.device_id) {
        $("fDeviceId").value = res.device_id;
        if (!$("fName").value.trim()) $("fName").value = `模拟设备 ${res.device_id}`;
      }
      if (res.line_id) $("fLineId").value = res.line_id;
      if (res.http_ingest_url) $("fHttpUrl").value = res.http_ingest_url;
      if (res.http_token) {
        $("fHttpToken").value = res.http_token;
        $("fClearHttpToken").checked = false;
      }
      if (res.mqtt_broker_host) $("fMqttHost").value = res.mqtt_broker_host;
      if (res.mqtt_broker_port) $("fMqttPort").value = String(res.mqtt_broker_port);
      if (res.mqtt_topic) $("fMqttTopic").value = res.mqtt_topic;
      if (res.mqtt_use_tls !== null && res.mqtt_use_tls !== undefined) {
        $("fMqttTls").checked = Boolean(res.mqtt_use_tls);
      }
      if (res.mqtt_username) $("fMqttUser").value = res.mqtt_username;
      if (res.mqtt_password) {
        $("fMqttPass").value = res.mqtt_password;
        $("fClearMqttPass").checked = false;
      }

      const fb = $("quickPairFeedback");
      fb.classList.remove("hidden");
      if (res.fields_found.length) {
        fb.textContent =
          `已识别格式 [${res.detected_format}]，自动填充字段：${res.fields_found.join(", ")}` +
          (res.warnings.length ? `（提示：${res.warnings.join("；")}）` : "");
        showToast(`快捷配对成功，已填充 ${res.fields_found.length} 项字段`, "success");
      } else {
        fb.textContent = res.warnings.join("；") || "未提取到有效字段";
      }
    } catch (err) {
      showToast(`解析失败：${err.message}`, "error");
    }
  }

  async function saveDeviceForm() {
    const simId = $("formSimId").value.trim();
    const protocol = selectedFormProtocol();

    const rawHeaders = $("fHttpHeaders").value.trim();
    const headersChanged = !simId || rawHeaders !== state.initialHttpHeadersText;
    let extraHeaders = {};
    if (headersChanged && rawHeaders) {
      try {
        extraHeaders = JSON.parse(rawHeaders);
      } catch {
        showToast("额外 HTTP Headers 必须是合法 JSON 对象", "error");
        return;
      }
    }

    let extraMetrics = [];
    const rawExtra = $("fExtraMetrics").value.trim();
    if (rawExtra) {
      try {
        extraMetrics = JSON.parse(rawExtra);
        if (!Array.isArray(extraMetrics)) throw new Error("not array");
      } catch {
        showToast("extra_metrics 必须是合法 JSON 数组", "error");
        return;
      }
    }

    const rpmMinRaw = $("fThrRpmMin").value.trim();
    const baseProfile = state.editingDevice ? state.editingDevice.profile : {};
    const profile = {
      ...baseProfile,
      nominal_temp: Number($("fNomTemp").value),
      temp_threshold: Number($("fThrTemp").value),
      nominal_vibration: Number($("fNomVib").value),
      vibration_threshold: Number($("fThrVib").value),
      nominal_current: Number($("fNomCurr").value),
      current_threshold: Number($("fThrCurr").value),
      nominal_rpm: Number($("fNomRpm").value),
      rpm_min_threshold: rpmMinRaw ? Number(rpmMinRaw) : null,
      extra_metrics: extraMetrics,
    };

    const body = {
      device_id: $("fDeviceId").value.trim().toLowerCase(),
      name: $("fName").value.trim(),
      line_id: $("fLineId").value.trim().toLowerCase(),
      device_type: $("fDeviceType").value,
      description: $("fDescription").value.trim(),
      protocol,
      interval_seconds: Number($("fInterval").value),
      http_ingest_url: $("fHttpUrl").value.trim(),
      http_timeout_seconds: Number($("fHttpTimeout").value),
      mqtt_broker_host: $("fMqttHost").value.trim(),
      mqtt_broker_port: Number($("fMqttPort").value),
      mqtt_topic: $("fMqttTopic").value.trim(),
      mqtt_qos: Number($("fMqttQos").value),
      mqtt_retain: $("fMqttRetain").checked,
      mqtt_client_id: $("fMqttClientId").value.trim(),
      mqtt_use_tls: $("fMqttTls").checked,
      mqtt_tls_insecure: $("fMqttTlsInsecure").checked,
      mqtt_username: $("fMqttUser").value.trim(),
      mqtt_keepalive: Number($("fMqttKeepalive").value),
      profile,
    };

    if (headersChanged) {
      body.http_headers = extraHeaders;
    }

    const newToken = $("fHttpToken").value.trim();
    const newPass = $("fMqttPass").value;
    if (simId) {
      if (newToken) body.http_token = newToken;
      body.clear_http_token = $("fClearHttpToken").checked;
      if (newPass) body.mqtt_password = newPass;
      body.clear_mqtt_password = $("fClearMqttPass").checked;
    } else {
      body.http_token = newToken;
      body.mqtt_password = newPass;
    }

    try {
      if (simId) {
        await api(`/api/devices/${encodeURIComponent(simId)}`, {
          method: "PATCH",
          body: JSON.stringify(body),
        });
        showToast("设备配置已更新并持久化", "success");
      } else {
        await api("/api/devices", {
          method: "POST",
          body: JSON.stringify(body),
        });
        showToast("已新增模拟设备（默认处于停止态）", "success");
      }
      closeModal("deviceModal");
      await refreshAll();
    } catch (err) {
      showToast(`保存失败：${err.message}`, "error");
    }
  }

  // ---- Fault Injection Modal ----
  function renderFaultModeGrid() {
    const grid = $("faultModeGrid");
    grid.innerHTML = FAULT_ORDER.map((mode) => {
      const m = faultMeta(mode);
      const active = state.selectedFaultMode === mode ? "active" : "";
      return `
        <button type="button" class="fault-option ${active}" data-mode="${escapeHtml(mode)}">
          <div class="fault-option-top">
            <strong>${escapeHtml(m.label)}</strong>
            <code>${escapeHtml(mode)}</code>
          </div>
          <small>${escapeHtml(m.description)}</small>
        </button>
      `;
    }).join("");

    $("packetLossRow").classList.toggle("hidden", state.selectedFaultMode !== "packet_loss");
    $("driftModeRow").classList.toggle("hidden", state.selectedFaultMode !== "sensor_drift");
  }

  function renderOverrideChips() {
    const container = $("overrideList");
    const entries = Object.entries(state.faultDraftOverrides);
    if (!entries.length) {
      container.innerHTML = `<span class="hint-text">当前无手动指标覆盖（可对温度、振动、电流、转速或任意专属指标指定强制值或偏置）</span>`;
      return;
    }
    container.innerHTML = entries
      .map(
        ([k, ov]) => `
        <span class="override-chip">
          <span>${escapeHtml(k)} = ${ov.mode === "offset" ? (ov.value >= 0 ? "+" : "") : ""}${escapeHtml(ov.value)} (${escapeHtml(ov.mode)})</span>
          <button type="button" data-remove-override="${escapeHtml(k)}" title="移除" aria-label="移除">×</button>
        </span>
      `
      )
      .join("");
  }

  function openFaultModal(device) {
    $("faultSimId").value = device.id;
    $("faultModalTitle").textContent = `人为故障注入：${device.name}`;
    $("faultModalSub").textContent = `${device.device_id} · ${device.protocol.toUpperCase()} · 即时生效并同步写入遥测帧`;

    state.selectedFaultMode = device.fault.mode || "normal";
    state.selectedFaultSeverity = device.fault.severity || "critical";
    state.selectedDriftMode = device.fault.drift_mode || "drift";
    state.faultDraftOverrides = JSON.parse(JSON.stringify(device.fault.metric_overrides || {}));

    $("faultIntensity").value = String(device.fault.intensity ?? 1.0);
    $("intensityVal").textContent = `${Number($("faultIntensity").value).toFixed(1)}x`;
    $("faultAutoRecover").value = String(device.fault.auto_recover_seconds ?? 0);
    $("faultPacketLoss").value = String(device.fault.packet_loss_rate ?? 0.45);
    $("packetLossVal").textContent = `${Math.round(Number($("faultPacketLoss").value) * 100)}%`;

    document.querySelectorAll("#severitySegment .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.sev === state.selectedFaultSeverity);
    });
    document.querySelectorAll("#driftModeSegment .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.drift === state.selectedDriftMode);
    });

    // Populate override metric choices
    const sel = $("overrideMetricSelect");
    const extras = (device.profile.extra_metrics || []).map(
      (s) => `<option value="${escapeHtml(s.key)}">${escapeHtml(s.label)} (${escapeHtml(s.key)})</option>`
    );
    sel.innerHTML =
      `<option value="temperature">温度 (temperature)</option>` +
      `<option value="vibration">振动 (vibration)</option>` +
      `<option value="current">电流 (current)</option>` +
      `<option value="rpm">转速 (rpm)</option>` +
      extras.join("") +
      `<option value="__custom__">+ 自定义扩展指标键...</option>`;
    $("overrideCustomKey").classList.add("hidden");
    $("overrideCustomKey").value = "";
    $("overrideValueInput").value = "";

    renderFaultModeGrid();
    renderOverrideChips();
    openModal("faultModal");
  }

  async function applyFaultFromModal(andSendOnce = false) {
    const simId = $("faultSimId").value;
    const payload = {
      mode: state.selectedFaultMode,
      severity: state.selectedFaultSeverity,
      intensity: Number($("faultIntensity").value),
      packet_loss_rate: Number($("faultPacketLoss").value),
      drift_mode: state.selectedDriftMode,
      auto_recover_seconds: Math.max(0, Number($("faultAutoRecover").value || 0)),
      metric_overrides: state.faultDraftOverrides,
    };
    try {
      await api(`/api/devices/${encodeURIComponent(simId)}/fault`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (andSendOnce) {
        const res = await api(`/api/devices/${encodeURIComponent(simId)}/send-once`, { method: "POST" });
        if (res.payload) showPayload(`${res.device.device_id} · 刚发送的故障帧`, res.payload);
        showToast(`已注入 ${payload.mode} 并发送 1 帧 (${res.outcome})`, res.ok ? "success" : "error");
      } else {
        showToast(`已应用故障配置：${faultMeta(payload.mode).label}`, "success");
      }
      closeModal("faultModal");
      await refreshAll();
    } catch (err) {
      showToast(`应用失败：${err.message}`, "error");
    }
  }

  async function handleResetAllFaults() {
    try {
      const res = await api("/api/fleet/reset-faults", { method: "POST" });
      showToast(`已将 ${res.affected} 台设备恢复正常稳态`, "success");
      await refreshAll();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ---- Event Wiring ----
  function bindEvents() {
    // Modal close buttons & backdrop click
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });
    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) backdrop.classList.add("hidden");
      });
    });

    // Global Escape & outside click for more menu
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeMoreMenu();
        document.querySelectorAll(".modal-backdrop:not(.hidden)").forEach((m) => m.classList.add("hidden"));
      }
    });
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".more-menu-wrap")) {
        closeMoreMenu();
      }
    });

    $("moreMenuBtn").addEventListener("click", (e) => {
      e.stopPropagation();
      toggleMoreMenu();
    });

    // Top & Toolbar buttons
    $("refreshBtn").addEventListener("click", () => {
      closeMoreMenu();
      refreshAll(false);
    });
    $("addDeviceBtn").addEventListener("click", () => openDeviceModal(null));
    $("emptyAddBtn").addEventListener("click", () => openDeviceModal(null));

    document.querySelectorAll(".fleet-toolbar .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".fleet-toolbar .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.protocolFilter = btn.dataset.proto;
        renderDevices();
      });
    });

    $("searchInput").addEventListener("input", (e) => {
      state.searchQuery = e.target.value;
      renderDevices();
    });

    $("startAllBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/fleet/start-all", { method: "POST" });
        showToast(`已启动 ${res.affected} 台模拟设备`, "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("stopAllBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/fleet/stop-all", { method: "POST" });
        showToast(`已停止 ${res.affected} 台模拟设备`, "info");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("resetAllFaultsBtn").addEventListener("click", handleResetAllFaults);
    $("anchorResetFaultsBtn").addEventListener("click", handleResetAllFaults);

    $("resetDefaultsBtn").addEventListener("click", async () => {
      closeMoreMenu();
      if (!window.confirm("确定停止所有运行中的设备并恢复为默认 5 台工业机器模板集吗？")) return;
      try {
        await api("/api/fleet/reset-defaults", { method: "POST" });
        showToast("已恢复默认工业设备模板集", "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("exportBtn").addEventListener("click", async () => {
      closeMoreMenu();
      try {
        const data = await api("/api/fleet/export");
        const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "ind-ops-simulator-templates.json";
        a.click();
        URL.revokeObjectURL(url);
        showToast("已导出脱敏模板 JSON（不含任何 Token 与密码）", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("importBtn").addEventListener("click", () => {
      closeMoreMenu();
      $("importJsonText").value = "";
      $("importFileInput").value = "";
      openModal("importModal");
    });

    $("importFileInput").addEventListener("change", async (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      $("importJsonText").value = await file.text();
    });

    $("confirmImportBtn").addEventListener("click", async () => {
      const raw = $("importJsonText").value.trim();
      if (!raw) {
        showToast("请先选择或粘贴模板 JSON", "error");
        return;
      }
      try {
        const parsed = JSON.parse(raw);
        const devices = Array.isArray(parsed) ? parsed : parsed.devices;
        if (!Array.isArray(devices)) throw new Error("JSON 必须包含 devices 数组");
        const res = await api("/api/fleet/import", {
          method: "POST",
          body: JSON.stringify({ mode: $("importMode").value, devices }),
        });
        showToast(`成功导入 ${res.imported} 台模拟设备模板`, "success");
        closeModal("importModal");
        await refreshAll();
      } catch (err) {
        showToast(`导入失败：${err.message}`, "error");
      }
    });

    // Device Card Actions (Event Delegation)
    $("deviceGrid").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-action]");
      if (!btn) return;
      const action = btn.dataset.action;
      const simId = btn.dataset.id;
      const device = state.devices.find((d) => d.id === simId);
      if (!device) return;

      try {
        if (action === "start") {
          await api(`/api/devices/${encodeURIComponent(simId)}/start`, { method: "POST" });
          showToast(`已启动 ${device.name}`, "success");
          await refreshAll();
        } else if (action === "stop") {
          await api(`/api/devices/${encodeURIComponent(simId)}/stop`, { method: "POST" });
          showToast(`已停止 ${device.name}`, "info");
          await refreshAll();
        } else if (action === "send-once") {
          const res = await api(`/api/devices/${encodeURIComponent(simId)}/send-once`, { method: "POST" });
          if (res.payload) showPayload(`${device.device_id} · 单帧 Payload`, res.payload);
          showToast(`${device.device_id}: ${res.summary}`, res.ok ? "success" : "error");
          await refreshAll();
        } else if (action === "fault") {
          openFaultModal(device);
        } else if (action === "reset-fault") {
          await api(`/api/devices/${encodeURIComponent(simId)}/fault/reset`, { method: "POST" });
          showToast(`${device.name} 已恢复正常稳态`, "success");
          await refreshAll();
        } else if (action === "edit") {
          openDeviceModal(device);
        } else if (action === "clone") {
          const cloned = await api(`/api/devices/${encodeURIComponent(simId)}/clone`, {
            method: "POST",
            body: JSON.stringify({}),
          });
          showToast(`已克隆新设备 ${cloned.device_id}`, "success");
          await refreshAll();
        } else if (action === "payload") {
          showPayload(
            `${device.device_id} · 最近一帧 ${device.protocol.toUpperCase()} Payload`,
            device.runtime.last_payload
          );
          $("payloadViewer").scrollIntoView({ behavior: "smooth", block: "nearest" });
        } else if (action === "delete") {
          if (!window.confirm(`确定删除模拟设备「${device.name}」(${device.device_id}) 吗？`)) return;
          await api(`/api/devices/${encodeURIComponent(simId)}`, { method: "DELETE" });
          showToast(`已删除 ${device.name}`, "info");
          await refreshAll();
        }
      } catch (err) {
        showToast(`操作失败：${err.message}`, "error");
      }
    });

    // Device Modal form interactions
    $("fDeviceType").addEventListener("change", (e) => {
      if (!state.editingDevice) {
        applyDeviceTypeDefaults(e.target.value);
      }
    });
    document.querySelectorAll('input[name="protocol"]').forEach((r) => {
      r.addEventListener("change", () => toggleProtocolSections(r.value));
    });

    $("fillLocalHttpBtn").addEventListener("click", () => {
      const devId = $("fDeviceId").value.trim() || "sim-device-01";
      $("fHttpUrl").value = `http://127.0.0.1:8000/api/ingest/http/${devId}`;
    });
    $("fillProdHttpBtn").addEventListener("click", () => {
      const devId = $("fDeviceId").value.trim() || "sim-device-01";
      $("fHttpUrl").value = `https://mas.aisort.cc.cd/api/ingest/http/${devId}`;
    });
    $("fillMqtt4Btn").addEventListener("click", () => {
      const lineId = $("fLineId").value.trim() || "line-a";
      const devId = $("fDeviceId").value.trim() || "sim-device-01";
      $("fMqttTopic").value = `factory/${lineId}/${devId}/telemetry`;
    });
    $("fillMqtt5Btn").addEventListener("click", () => {
      const lineId = $("fLineId").value.trim() || "line-a";
      const devId = $("fDeviceId").value.trim() || "sim-device-01";
      $("fMqttTopic").value = `factory/${lineId}/device/${devId}/telemetry`;
    });

    $("parseQuickPairBtn").addEventListener("click", handleQuickPair);
    $("saveDeviceBtn").addEventListener("click", saveDeviceForm);

    // Fault Modal interactions
    $("faultModeGrid").addEventListener("click", (e) => {
      const btn = e.target.closest(".fault-option");
      if (!btn) return;
      state.selectedFaultMode = btn.dataset.mode;
      renderFaultModeGrid();
    });

    $("severitySegment").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      state.selectedFaultSeverity = btn.dataset.sev;
      document.querySelectorAll("#severitySegment .seg-btn").forEach((b) => {
        b.classList.toggle("active", b === btn);
      });
    });

    $("driftModeSegment").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      state.selectedDriftMode = btn.dataset.drift;
      document.querySelectorAll("#driftModeSegment .seg-btn").forEach((b) => {
        b.classList.toggle("active", b === btn);
      });
    });

    $("faultIntensity").addEventListener("input", (e) => {
      $("intensityVal").textContent = `${Number(e.target.value).toFixed(1)}x`;
    });

    $("faultPacketLoss").addEventListener("input", (e) => {
      $("packetLossVal").textContent = `${Math.round(Number(e.target.value) * 100)}%`;
    });

    document.querySelectorAll("[data-recover]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("faultAutoRecover").value = btn.dataset.recover;
      });
    });

    $("overrideMetricSelect").addEventListener("change", (e) => {
      $("overrideCustomKey").classList.toggle("hidden", e.target.value !== "__custom__");
    });

    $("addOverrideBtn").addEventListener("click", () => {
      const sel = $("overrideMetricSelect").value;
      const key = sel === "__custom__" ? $("overrideCustomKey").value.trim().toLowerCase() : sel;
      const valRaw = $("overrideValueInput").value.trim();
      const val = Number(valRaw);
      if (!key) {
        showToast("请输入有效的指标键名", "error");
        return;
      }
      if (!valRaw || !Number.isFinite(val)) {
        showToast("请输入合法数值", "error");
        return;
      }
      state.faultDraftOverrides[key] = {
        mode: $("overrideModeSelect").value,
        value: val,
      };
      $("overrideValueInput").value = "";
      renderOverrideChips();
    });

    $("overrideList").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-remove-override]");
      if (!btn) return;
      delete state.faultDraftOverrides[btn.dataset.removeOverride];
      renderOverrideChips();
    });

    $("applyFaultBtn").addEventListener("click", () => applyFaultFromModal(false));
    $("applyAndSendBtn").addEventListener("click", () => applyFaultFromModal(true));
    $("resetFaultModalBtn").addEventListener("click", async () => {
      const simId = $("faultSimId").value;
      try {
        await api(`/api/devices/${encodeURIComponent(simId)}/fault/reset`, { method: "POST" });
        showToast("已一键恢复正常并清空指标覆盖", "success");
        closeModal("faultModal");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Logs & Payload Inspector
    $("logDeviceFilter").addEventListener("change", (e) => {
      state.logDeviceFilter = e.target.value;
      refreshAll(true);
    });
    $("logLevelFilter").addEventListener("change", (e) => {
      state.logLevelFilter = e.target.value;
      refreshAll(true);
    });
    $("clearLogsBtn").addEventListener("click", async () => {
      try {
        await api("/api/logs", { method: "DELETE" });
        state.logs = [];
        renderLogs();
        showToast("已清空实时日志", "info");
      } catch (err) {
        showToast(err.message, "error");
      }
    });
    $("logList").addEventListener("click", (e) => {
      const row = e.target.closest(".log-row");
      if (!row) return;
      const seq = Number(row.dataset.logSeq);
      const entry = state.logs.find((l) => l.seq === seq);
      if (!entry) return;
      state.activeLogSeq = seq;
      renderLogs();
      showPayload(
        `#${entry.seq} · ${entry.device_id} (${entry.protocol.toUpperCase()}) · ${formatTimeShort(entry.ts)}`,
        entry.payload_preview
      );
    });
    $("copyPayloadBtn").addEventListener("click", async () => {
      const txt = $("payloadViewer").textContent || "";
      try {
        await navigator.clipboard.writeText(txt);
        showToast("已复制 Payload JSON", "success");
      } catch {
        showToast("复制失败，请手动选中复制", "error");
      }
    });
  }

  async function init() {
    initTheme();
    bindEvents();
    try {
      state.meta = await api("/api/meta");
    } catch (err) {
      showToast(`初始化元数据失败：${err.message}`, "error");
    }
    await refreshAll(false);
    state.pollingTimer = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        refreshAll(true);
      }
    }, 1500);
  }

  init();
})();
