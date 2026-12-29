"use strict";

const monKinds = {
  machine: "计算服务器",
  power_shelf: "电源框",
  switch_bmc: "NVSwitch",
};
const monStates = {
  failing: ["采集异常", "red"],
  unknown: ["状态未知", "gray"],
  pending: ["等待采集", "blue"],
  ok: ["采集正常", "green"],
};
const monIntervals = [
  ["30", "30 秒"],
  ["60", "1 分钟"],
  ["300", "5 分钟"],
  ["600", "10 分钟"],
  ["1800", "30 分钟"],
];
state.monFilters = { status: "", kind: "", rack: "", query: "" };
state.mon = null;
state.monStatus = null;
state.monError = "";
state.monBusy = false;

sectionReads.monitorConfig = async () => {
  try {
    state.mon = await api("/api/monitoring");
  } catch (error) {
    state.mon = null;
    throw error;
  }
};
sectionReads.monitoring = async () => {
  await sectionReads.monitorConfig();
  state.monError = "";
  state.monStatus = null;
  if (!state.mon.enabled) return;
  try {
    state.monStatus = await api("/api/monitoring/status");
  } catch (error) {
    state.monError = error.message;
  }
};

function monBinding(d) {
  if (!d.monitoring_id || !state.mon) return null;
  const endpoint = state.mon.active.find((e) => e.id === d.monitoring_id);
  if (!endpoint) return null;
  const version =
    d.status === "registered"
      ? d.registration.revision
      : d.revision || d.native_revision || "";
  return { endpoint, stale: state.mon.bindings[d.monitoring_id] !== version };
}
function monDeviceCell(d) {
  if (!d.monitoring_id) return "—";
  if (!state.mon) return badge("暂不可用");
  if (!state.mon.enabled) return badge("未开放");
  const bound = monBinding(d);
  if (bound?.endpoint.external)
    return badge(bound.stale ? "待核对" : "外部监控", "blue");
  return bound?.stale
    ? badge("待同步", "amber")
    : bound
      ? badge("已启用", "green")
      : badge("未启用");
}
function monBlocked(devices) {
  if (!state.mon) return "暂时无法读取监控配置";
  if (!state.mon.enabled) return "站点未开放硬件监控";
  if (state.monBusy) return "正在下发监控配置";
  if (state.mon.drift.detected) return "运行配置有变化，请先在硬件监控页核对";
  if (!devices.length || devices.some((d) => !d.monitoring_id))
    return "请选择本地登记的计算服务器、电源框或 NVSwitch，地址规划记录不支持监控";
  if (devices.length > 256) return "一次最多选择 256 台设备";
  return "";
}
function monRowAction(d) {
  if (!d.monitoring_id) return "";
  const binding = monBinding(d);
  if (binding?.endpoint.external)
    return eqAction(
      "核对外部监控",
      "mon-enable",
      monBlocked([d]),
      false,
      eqAttr(d.id),
    );
  return eqAction(
    !binding ? "启用监控" : binding.stale ? "同步监控" : "停用监控",
    binding && !binding.stale ? "mon-disable" : "mon-enable",
    monBlocked([d]),
    false,
    eqAttr(d.id),
  );
}
function monBatchActions() {
  const devices = equipmentSelectedDevices();
  const bound = devices.map(monBinding);
  const all = bound.length > 0 && bound.every(Boolean);
  const blocked = monBlocked(devices);
  return eqMenu(
    "硬件监控",
    eqAction(
      all && bound.some((b) => b.stale) ? "同步监控" : "启用监控",
      "mon-enable",
      blocked ||
        (all && !bound.some((b) => b.stale) ? "所选设备均已启用监控" : ""),
    ) +
      eqAction(
        "停用监控",
        "mon-disable",
        blocked ||
          (bound.some((b) => b?.endpoint.external)
            ? "外部端点由原配置管理，不能停用"
            : "") ||
          (all ? "" : "请只勾选已启用监控的设备"),
      ),
  );
}
function monService() {
  const h = state.monStatus?.health;
  if (!state.mon?.enabled) return badge("未启用");
  if (!h) return badge("状态未知");
  if (!h.reachable || h.ready_replicas === 0) return badge("服务不可用", "red");
  return h.ready_replicas == null
    ? badge("可访问", "blue")
    : badge("运行正常", "green");
}
function monRows() {
  const status = new Map(
    (state.monStatus?.endpoints || []).map((e) => [e.id, e]),
  );
  return (state.mon?.active || [])
    .map((e) => {
      const s = status.get(e.id);
      const valid =
        s && e.ip === s.ip && e.mac === s.mac && !state.mon.drift.detected;
      return {
        ...e,
        ...(valid
          ? s
          : {
              history: s && e.ip === s.ip && e.mac === s.mac ? s.history : [],
              state: "unknown",
              detail:
                state.monError ||
                (state.mon.drift.detected && state.mon.drift.reason) ||
                "暂时无法确认采集状态。",
            }),
      };
    })
    .sort(
      (a, b) => monGroupOrder.indexOf(a.state) - monGroupOrder.indexOf(b.state),
    );
}
function monConfigBadge(e) {
  const current = state.mon.registered?.[e.id];
  if (state.mon.drift.detected) return badge("配置不一致", "amber");
  if (e.external)
    return badge(
      current?.revision === state.mon.bindings[e.id]
        ? "外部配置"
        : "外部 · 待核对",
      "blue",
    );
  if (current && current.revision !== state.mon.bindings[e.id])
    return badge("待同步", "amber");
  return state.mon.applied?.status === "needs_attention"
    ? badge("待核对", "amber")
    : badge("已下发", "green");
}
const monHints = {
  failing: "未读到数据或部分传感器读取失败",
  unknown: "服务不可用、配置变化或采集轮次未更新",
  pending: "等待首次采集或下一轮确认",
  ok: "已观察到采集轮次更新且有传感器数据",
};
// 把用户最关心的“尚未确认”和“已正常”放在前面；空分组在页面中不占位。
const monGroupOrder = ["pending", "ok", "failing", "unknown"];
function monTime(t) {
  if (!t) return "—";
  const d = new Date(t * 1000);
  return d.toDateString() === new Date().toDateString()
    ? d.toTimeString().slice(0, 8)
    : when(t).slice(5, 19).replace("T", " ");
}
function monTimeline(e) {
  const end = Math.floor(
    (state.monStatus?.checked_at || Date.now() / 1000) / 30,
  );
  const points = new Map(
    (e.history || []).map((p) => [Math.floor(p.at / 30), p]),
  );
  const bars = Array.from({ length: 30 }, (_, i) => {
    const p = points.get(end - 29 + i);
    const title = p
      ? monTime(p.at) + " " + monStates[p.state][0]
      : "暂无检查记录";
    return `<i data-health="${p?.state || "empty"}" title="${esc(title)}"></i>`;
  }).join("");
  const history = e.history || [];
  return `<div class="mon-timeline" role="img" aria-label="最近检查记录，共 ${history.length} 次检查，${history.filter((p) => p.state === "failing").length} 次异常">${bars}</div>`;
}
function monGroup(key, devices) {
  const [title, color] = monStates[key];
  const rows = devices.map(
    (e) => `<tr>
 <td><button class="link-button" data-live="mon-detail" ${eqAttr(e.id)}>${esc(e.serial)}</button><span class="live-small">${esc(monKinds[e.kind])} · ${esc(e.rack_id || "未分配机柜")}</span></td>
 <td><span class="live-code">${esc(e.ip)}${e.port === 443 ? "" : ":" + esc(e.port)}</span><span class="live-small">${esc(e.mac)}</span></td>
 <td>${monConfigBadge(e)}</td>
 <td>${monTimeline(e)}<span class="live-small mon-reason" title="${esc(e.detail)}">${esc(e.detail)}</span></td>
 <td>${monTime(e.last_good)}</td>
 <td>${button("详情", "mon-detail", false, eqAttr(e.id))}</td></tr>`,
  );
  return `<section class="mon-group"><header><h2>${badge(title, color)} ${devices.length} 台</h2><span>${monHints[key]}</span></header>${rows.length ? table(["设备 / 机柜", "控制器地址", "监控配置", "近 15 分钟 · 从左到右", "上次确认正常", "操作"], rows) : '<div class="mon-none">当前分组没有匹配的设备</div>'}</section>`;
}
function monitoringPage() {
  const m = state.mon;
  const statusInterval = m?.status_poll_seconds || 300;
  const statusIntervalLabel =
    statusInterval % 60 === 0
      ? `${statusInterval / 60} 分钟`
      : `${statusInterval} 秒`;
  const head = heading(
    "硬件监控",
    "查看计算服务器、电源框和 NVSwitch 的采集状态与近期检查记录。",
    button("监控设置", "mon-access", false, m?.enabled ? "" : "disabled") +
      button("下发记录", "mon-history", false, m ? "" : "disabled") +
      button("管理设备", "mon-devices", true),
  );
  if (!m)
    return (
      head +
      `<div class="live-empty">${esc(state.readErrors.monitoring || "正在读取监控配置…")}</div>`
    );
  if (!m.enabled)
    return head + '<div class="live-empty">站点尚未启用硬件监控服务。</div>';
  const all = monRows(),
    f = state.monFilters,
    h = state.monStatus?.health;
  const alerts = [
    state.monError,
    m.drift.detected ? m.drift.reason : "",
    ...(m.warnings || []),
    m.applied && m.applied.status !== "applied" ? m.applied.message : "",
    h &&
    (!h.reachable ||
      h.ready_replicas === 0 ||
      h.ready_replicas == null ||
      h.message?.includes("无法"))
      ? h.message
      : "",
  ].filter(Boolean);
  if (!all.length) f.status = "";
  const summary = [
    ["", "监控设备"],
    ["pending", "等待采集"],
    ["ok", "采集正常"],
    ["failing", "采集异常"],
    ["unknown", "状态未知"],
  ]
    .map(
      ([key, title]) =>
        `<button type="button" class="mon-stat" ${all.length ? "" : "disabled"} data-live="mon-stat" data-state="${key}" aria-pressed="${f.status === key}"><span>${title}</span><strong>${key ? all.filter((e) => e.state === key).length : all.length}</strong></button>`,
    )
    .join("");
  const bar = `<section class="mon-overview"><div class="mon-service"><strong>采集服务</strong>${monService()}<span>就绪副本 ${h?.ready_replicas ?? "—"}</span><span>检查间隔 ${statusIntervalLabel}</span><span>最近检查 ${monTime(state.monStatus?.checked_at)}</span></div><div class="mon-stats">${summary}</div></section>`;
  const start =
    head +
    alerts
      .map((a) => `<div class="live-error" role="alert">${esc(a)}</div>`)
      .join("") +
    bar;
  if (!all.length)
    return (
      start +
      `<section class="mon-onboard"><h2>还没有启用监控的设备</h2>
      <p>在纳管设备中选择已登记的计算服务器、电源框或 NVSwitch，核对控制器地址、MAC、序列号和只读凭据，再启用监控。</p>
      ${button("前往纳管设备", "mon-devices", true)}</section>` +
      `<div class="mon-guide">${monGroupOrder
        .map((key) => {
          const [label, color] = monStates[key];
          return `<div>${badge(label, color)}<span>${monHints[key]}</span></div>`;
        })
        .join("")}</div>`
    );
  const racks = [...new Set(all.map((e) => e.rack_id).filter(Boolean))].sort();
  const filters =
    '<div class="equipment-device-filters">' +
    selectField(
      "mon-rack",
      "机柜",
      [["", "全部机柜"], ...racks.map((r) => [r, r])],
      f.rack,
    ) +
    selectField(
      "mon-kind",
      "设备类型",
      [["", "全部类型"], ...Object.entries(monKinds)],
      f.kind,
    ) +
    inputField("mon-query", "搜索序列号、IP 或 MAC", f.query) +
    "</div>";
  const visible = all.filter(
    (e) =>
      (!f.status || e.state === f.status) &&
      (!f.rack || e.rack_id === f.rack) &&
      (!f.kind || e.kind === f.kind) &&
      [e.ip, e.serial, e.mac]
        .join(" ")
        .toLowerCase()
        .includes(f.query.trim().toLowerCase()),
  );
  const keys = (f.status ? [f.status] : monGroupOrder).filter(
    (key) => f.status || visible.some((e) => e.state === key),
  );
  const legend = monGroupOrder
    .map((k) => {
      const [label] = monStates[k];
      return `<span><i data-health="${k}"></i>${label}</span>`;
    })
    .join("");
  return (
    start +
    filters +
    `<div class="mon-legend">${legend}<span><i data-health="empty"></i>无记录</span><span>每格代表一次 PXEye 检查，检查时间以 PXEye 为准</span></div>` +
    (keys.length
      ? keys
          .map((key) =>
            monGroup(
              key,
              visible.filter((e) => e.state === key),
            ),
          )
          .join("")
      : '<div class="mon-none">当前筛选没有设备</div>')
  );
}
function monAccess() {
  const { target, dashboards } = state.mon;
  const url = `http://${target.service}.${target.namespace}.svc:${target.port}/telemetry`;
  const downloads = [
    ["compute-bmc", "计算服务器"],
    ["power-shelf", "电源框"],
    ["switch-bmc", "NVSwitch"],
  ]
    .map(([kind, label]) => {
      const links = dashboards
        .filter((d) => d.name.startsWith("pxeye-" + kind))
        .sort(
          (a, b) => Number(b.language === "zh") - Number(a.language === "zh"),
        )
        .map((d) => {
          const lang = d.language === "zh" ? "中文" : "English";
          return `<a href="${esc(d.url)}" download aria-label="下载${label}看板（${lang} JSON）">${lang} JSON</a>`;
        })
        .join("");
      return `<div class="mon-download"><strong>${label}</strong>${links || "<span>暂无可下载的看板</span>"}</div>`;
    })
    .join("");
  const current = String(state.mon.status_poll_seconds ?? 300);
  const options = monIntervals.some(([value]) => value === current)
    ? monIntervals
    : [...monIntervals, [current, current + " 秒"]];
  state.wizard = { resource: "mon-access", current };
  modal(
    "监控设置",
    "状态检查与外部监控接入",
    `<section class="mon-access">
      <h3>状态检查</h3>
      <p>仅调整 PXEye 读取采集服务状态的频率，不影响 NICo 采集 BMC 数据的周期。</p>
      <div class="mon-interval">${selectField("mon-status-interval", "检查间隔", options, current)}
      <div id="mon-save-wrap" hidden>${button("保存", "mon-interval-save", true)}</div></div>
    </section>
    <section class="mon-access">
      <h3>Prometheus 抓取地址</h3>
      <p>仅限集群内访问。请在 Prometheus 中配置抓取任务。</p>
      <div class="mon-url"><code id="mon-url">${esc(url)}</code>${button("复制地址", "mon-copy")}</div>
    </section>
    <section class="mon-access">
      <h3>Grafana 看板</h3>
      <p>按设备类型下载 JSON，在 Grafana 中导入并选择对应的 Prometheus 数据源。</p>
      ${downloads}
    </section>`,
    button("关闭", "close"),
  );
  $(".overlay-backdrop").classList.add("drawer-backdrop");
  $(".modal").classList.replace("wide", "drawer");
}
function monDetail(id) {
  const e = monRows().find((r) => r.id === id);
  if (!e) return toast("设备已变化，请刷新。");
  const current = state.mon.registered?.[id];
  state.wizard = { resource: "mon-detail" };
  modal(
    "采集详情",
    e.serial,
    defs([
      ["设备类型", esc(monKinds[e.kind])],
      ["监控地址", esc(e.ip) + ":" + esc(e.port)],
      ...(current && current.revision !== state.mon.bindings[id]
        ? [
            ["登记地址", esc(current.bmc_ip)],
            ["登记 MAC", esc(current.bmc_mac || "—")],
            ["登记机柜", esc(current.rack_id || "—")],
          ]
        : []),
      ["控制器 MAC", esc(e.mac)],
      ["机柜", esc(e.rack_id || "—")],
      ["监控配置", monConfigBadge(e)],
      ["采集状态", badge(...monStates[e.state])],
      ["指标样本数", e.metric_samples ?? "—"],
      ["累计采集失败", e.failures ?? "—"],
      ["上次确认正常", when(e.last_good)],
      ["最近检查", when(state.monStatus?.checked_at)],
    ]) +
      `<div class="live-note">${esc(e.detail)}</div><h3>近 15 分钟检查记录</h3>${monTimeline(e)}<p class="live-small">仅记录 PXEye 观察到的状态。采集服务未提供单次读数的准确时间。</p>` +
      table(
        ["检查时间", "采集状态"],
        [...(e.history || [])]
          .reverse()
          .map(
            (p) =>
              `<tr><td>${monTime(p.at)}</td><td>${badge(...monStates[p.state])}</td></tr>`,
          ),
      ),
    button("关闭", "close") +
      button("前往设备管理", "mon-devices", true, eqAttr(e.id)),
  );
  $(".overlay-backdrop").classList.add("drawer-backdrop");
  $(".modal").classList.replace("wide", "drawer");
}
function monHistory() {
  state.wizard = { resource: "mon-history" };
  const labels = {
    applied: "已下发",
    failed: "下发失败",
    needs_attention: "待核对",
    disabled: "已停用",
  };
  const rows = [...state.mon.history]
    .reverse()
    .map(
      (h) =>
        `<tr><td>${esc(h.revision)}</td><td>${when(h.applied_at)}</td><td>${h.endpoint_count}</td><td>${esc(labels[h.status] || h.status)}</td><td>${h.status === "applied" && h.revision !== state.mon.applied?.revision ? button("恢复", "mon-rollback", false, `data-revision="${h.revision}"`) : "—"}</td></tr>`,
    );
  modal(
    "下发记录",
    "最近的监控配置变更",
    table(["版本", "时间", "设备数", "结果", "操作"], rows),
    (state.mon.active.some((e) => !state.mon.bindings[e.id])
      ? button("恢复接入前配置", "mon-restore")
      : "") + button("关闭", "close"),
  );
}
const monImpact = "更新采集服务可能短暂中断采集，不会重启设备。";
const monFirst =
  "首次启用会将采集来源切换为本页管理的设备，关闭原生 API 发现、健康上报、日志和漏液采集。如有其他业务依赖，请取消操作。";
async function monPreview(mode, id) {
  const devices = id
    ? state.equipment.devices.filter((d) => d.id === id)
    : equipmentSelectedDevices();
  const reason = monBlocked(devices);
  if (reason) return toast(reason);
  const request = {
    devices: devices.map((d) => d.id),
    expected_revision: state.mon.revision,
    mode,
  };
  const action =
    mode === "disable"
      ? "停用"
      : devices.every((d) => monBinding(d))
        ? "同步"
        : "启用";
  const w = { resource: "mon-preview", request, single: !!id };
  state.wizard = w;
  modal(
    action + "硬件监控",
    "正在核对设备和运行配置",
    '<div class="live-empty">正在检查…</div>' + eqError(),
    button("取消", "close"),
  );
  let check;
  try {
    check = await api("/api/monitoring/device-preview", request, {
      readOnly: true,
    });
  } catch (error) {
    if (state.wizard !== w) return;
    modal(
      action + "硬件监控",
      error.message || "检查未通过",
      '<div class="live-note">未下发任何变更，已有监控配置保持不变。</div>',
      button("关闭", "close"),
    );
    return;
  }
  if (state.wizard !== w) return;
  w.localOnly = check.local_only;
  w.request.token = check.token;
  w.skipped = check.rows.filter((r) => r.problem).map((r) => r.id);
  const count = check.rows.length - w.skipped.length;
  const confirm = check.local_only ? "关联" : action;
  const rows = check.rows
    .sort((a, b) => Number(!!b.problem) - Number(!!a.problem))
    .map(
      (r) =>
        `<tr><td>${esc(r.serial || "未填写")}</td><td>${esc(r.ip || "—")}</td><td>${r.problem ? badge("跳过", "amber") + " " + esc(r.problem) : r.rack_override ? badge("已覆盖机柜", "blue") + " " + esc(r.rack_override.from || "未填写") + " → " + esc(r.rack_override.to || "未填写") : badge(r.external ? "已匹配外部端点" : mode === "disable" ? "移除" : r.sync ? "同步" : "新增", "green")}</td><td>${r.problem ? button("核对信息", "mon-fix", false, eqAttr(r.id)) : ""}</td></tr>`,
    );
  const note = check.restore
    ? "停用最后一台由 PXEye 管理的设备将恢复原配置，保留外部端点。"
    : check.coexist
      ? "保留外部端点和原凭据。身份一致时允许覆盖机柜信息，凭据和其他端点字段保持不变。"
      : check.first
        ? monFirst
        : "";
  modal(
    action + "硬件监控",
    `已选 ${rows.length} 台 · 可处理 ${count} 台 · 跳过 ${w.skipped.length} 台 · 保留原端点 ${check.retained} 个`,
    table(["设备序列号", "控制器地址", "检查结果", ""], rows) +
      (mode === "enable" && devices.some((d) => d.kind === "server")
        ? '<div class="live-note">计算服务器使用设备登记时保存的 BMC 凭据。请确认已配置只读账号，PXEye 不会自动验证账号权限。</div>'
        : "") +
      (check.local_only
        ? '<div class="live-note">确认后仅将匹配的设备关联到硬件监控列表，不更改采集配置或重启采集服务。</div>'
        : check.token
          ? `<div class="live-note live-warning">${note} ${check.update_notice ? esc(check.update_notice) + "不会重启设备。" : monImpact}</div>`
          : '<div class="live-note">没有可处理的设备。请核对上方提示，已有监控和凭据保持不变。</div>') +
      eqError(),
    button("取消", "close") +
      (check.token
        ? button(
            `确认${confirm} ${count} 台`,
            "mon-confirm",
            true,
          )
        : ""),
  );
}
async function monSubmit() {
  const w = state.wizard;
  if (state.monBusy) return;
  state.monBusy = true;
  const target = $("#resource-error");
  target.textContent = w.localOnly
    ? "正在关联…"
    : "正在下发，请等待采集服务就绪…";
  try {
    await busy(async () => {
      const body = w.request;
      const response = await api(
        "/api/monitoring/" +
          (body.mode
            ? "device-apply"
            : w.resource === "mon-restore"
              ? "disable"
              : "rollback"),
        {
          ...body,
          confirmation:
            body.mode ||
            (w.resource === "mon-restore" ? "disable" : "rollback"),
        },
      );
      if (state.wizard === w) close();
      const skipped = w.skipped || [];
      toast(
        (skipped.length ? `已跳过 ${skipped.length} 台。` : "") +
          response.result.message,
      );
      if (w.request.mode && !w.single) equipmentSetSelection(skipped);
    });
  } finally {
    state.monBusy = false;
    await refreshPage();
  }
}
registerActions(
  "monitoring.js",
  [
    "mon-enable",
    "mon-disable",
    "mon-confirm",
    "mon-history",
    "mon-restore",
    "mon-rollback",
    "mon-stat",
    "mon-detail",
    "mon-devices",
    "mon-interval-save",
    "mon-fix",
    "mon-access",
    "mon-copy",
  ],
  async (event) => {
    const {
      live,
      id,
      revision,
      state: filter,
    } = event.target.closest("[data-live]").dataset;
    switch (live) {
      case "mon-interval-save": {
        const w = state.wizard,
          input = $("#mon-status-interval");
        const save = event.target.closest("button");
        if (input.disabled || input.value === w.current) return;
        input.disabled = save.disabled = true;
        try {
          const response = await api("/api/monitoring/set-interval", {
            seconds: Number(input.value),
          });
          state.mon = response;
          if (state.wizard === w) {
            w.current = String(response.status_poll_seconds);
            $("#mon-save-wrap").hidden = true;
          }
          toast("检查间隔已保存");
          render();
        } catch (error) {
          toast(error.message);
        } finally {
          input.disabled = save.disabled = false;
        }
        return;
      }
      case "mon-stat":
        state.monFilters.status =
          state.monFilters.status === filter ? "" : filter;
        return render();
      case "mon-history":
        return monHistory();
      case "mon-detail":
        return monDetail(id);
      case "mon-devices": {
        const row = state.mon?.active.find((e) => e.id === id);
        if (state.wizard) close();
        state.deviceView = "managed";
        state.equipmentFilters = {
          search: row?.serial || "",
          kind: "",
          rack: "",
        };
        return navigate("devices");
      }
      case "mon-enable":
      case "mon-disable":
        return monPreview(live.slice(4), id);
      case "mon-fix": {
        const d = state.equipment.devices.find((x) => x.id === id);
        if (!d) return toast("设备已变化，请刷新。");
        close();
        return d.status === "registered"
          ? registrationDialog(d)
          : equipmentEdit(d.id, d.kind);
      }
      case "mon-restore":
        state.wizard = {
          resource: "mon-restore",
          request: { expected_revision: state.mon.revision },
        };
        return modal(
          "恢复接入前配置",
          "将停用 PXEye 管理的监控",
          `<div class="live-note live-warning">包含旧版下发的端点。恢复后请从纳管设备列表重新启用监控。${monImpact}</div>` +
            eqError(),
          button("取消", "close") + button("确认恢复", "mon-confirm", true),
        );
      case "mon-rollback":
        state.wizard = {
          resource: "mon-rollback",
          request: {
            revision: Number(revision),
            expected_revision: state.mon.revision,
          },
        };
        return modal(
          "恢复监控配置",
          "版本 " + revision,
          `<div class="live-note live-warning">将用该版本的设备清单替换当前监控范围，不恢复旧密码。${state.mon.applied ? "" : monFirst} ${monImpact}</div>` +
            eqError(),
          button("取消", "close") + button("确认恢复", "mon-confirm", true),
        );
      case "mon-confirm":
        return monSubmit();
      case "mon-access":
        return monAccess();
      case "mon-copy":
        try {
          await navigator.clipboard.writeText($("#mon-url").textContent);
          toast("地址已复制");
        } catch {
          const code = $("#mon-url");
          if (code) window.getSelection()?.selectAllChildren(code);
          toast("浏览器无法自动复制，请手动复制抓取地址。");
        }
    }
  },
);
observeUI("change", "monitoring.js", ({ target }) => {
  if (target.id === "mon-status-interval") {
    $("#mon-save-wrap").hidden = target.value === state.wizard.current;
  }
  if (["mon-rack", "mon-kind"].includes(target.id)) {
    state.monFilters[target.id.slice(4)] = target.value;
    render();
  }
});
observeUI("input", "monitoring.js", ({ target }) => {
  if (target.id !== "mon-query") return;
  state.monFilters.query = target.value;
  const pos = target.selectionStart;
  render();
  $("#mon-query").focus();
  $("#mon-query").setSelectionRange(pos, pos);
});
let monPolling = false;
registerPoller(
  "monitoring.js",
  ["monitoring"],
  async () => {
    if (
      !state.csrf ||
      state.wizard ||
      state.monBusy ||
      monPolling ||
      document.hidden ||
      document.activeElement?.id === "mon-query"
    )
      return;
    monPolling = true;
    try {
      await readSection("monitoring", sectionReads.monitoring);
    } finally {
      monPolling = false;
    }
  },
  30000,
);
