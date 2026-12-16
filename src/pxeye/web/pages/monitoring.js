"use strict";
// Hardware monitoring: manages the power shelf / switch BMC endpoints scraped by the
// hardware health service. It never needs NICo Core; every call goes to /api/monitoring.

const monKinds = { power_shelf: "供电框", switch_bmc: "交换机 BMC" };
const monStates = {
  ok: ["采集正常", "green"],
  failing: ["采集失败", "red"],
  pending: ["等待首轮采集", "blue"],
  unknown: ["未知", "gray"],
};
const monRunStates = {
  success: ["成功", "green"],
  applied: ["成功", "green"],
  ok: ["成功", "green"],
  failed: ["失败", "red"],
  error: ["失败", "red"],
  pending: ["进行中", "blue"],
  running: ["进行中", "blue"],
  needs_attention: ["需处理", "amber"],
  disabled: ["已停用", "gray"],
};
const monFields = {
  kind: "类型",
  ip: "IP",
  port: "端口",
  mac: "MAC",
  serial: "SN",
  rack_id: "机柜",
  credentials_profile: "凭据 profile",
};
state.mon = null;
state.monStatus = null;
state.monStatusError = "";
state.monTab = "endpoints";
state.monDraft = [];
state.monDirty = false;
state.monBusy = "";
state.monPreview = null;
state.monErrors = [];
state.monCred = { name: "", username: "" };
state.monPort = null; // null: follow target.port (default 9009)
let monIdSeq = 0;

const monBadge = (map, key) => badge(...(map[key] || [key || "未知", "gray"]));
const monPort = (t) => String(t?.port || 9009);
const monClone = (v) => JSON.parse(JSON.stringify(v));
const monTime = (v) =>
  typeof v === "number" ? when(v > 1e12 ? v / 1000 : v) : v ? esc(v) : "—";
// Rows get a stable client-side id so validation errors (keyed by id) map back to the row.
const monNewId = () =>
  `ep-${Date.now().toString(36)}${(monIdSeq++).toString(36)}`;
const monEmptyRow = () => ({
  id: monNewId(),
  kind: "power_shelf",
  ip: "",
  port: "",
  mac: "",
  serial: "",
  rack_id: "",
  credentials_profile: "",
});
const monNormalize = (e) => ({
  ...monEmptyRow(),
  ...e,
  port: e.port ?? "",
  rack_id: e.rack_id ?? "",
  serial: e.serial ?? "",
  mac: e.mac ?? "",
  credentials_profile: e.credentials_profile ?? "",
});
const monPayload = () =>
  state.monDraft.map((r) => {
    const port = String(r.port).trim();
    return {
      ...(r.id ? { id: r.id } : {}),
      kind: r.kind,
      ip: r.ip.trim(),
      port: port === "" ? null : Number(port),
      mac: r.mac.trim(),
      serial: r.serial.trim(),
      rack_id: r.rack_id.trim(),
      credentials_profile: r.credentials_profile,
    };
  });

sectionReads.monitoring = async () => {
  const [config, status] = await Promise.all([
    api("/api/monitoring"),
    api("/api/monitoring/status").then(
      (v) => ({ v }),
      (e) => ({ e }),
    ),
  ]);
  state.mon = config;
  if (status.v) {
    state.monStatus = status.v;
    state.monStatusError = "";
  } else state.monStatusError = status.e.message;
  if (!state.monDirty) {
    state.monDraft = (config.endpoints || []).map(monNormalize);
    state.monErrors = [];
  }
};

// Runs a write operation: disables the page buttons, shows progress, reports errors.
async function monAct(label, work) {
  if (state.monBusy) return;
  state.monBusy = label;
  render();
  try {
    return await work();
  } catch (error) {
    if (error.code === "REVISION_CONFLICT")
      toast(
        "配置已被其他操作修改（版本冲突），请点击“刷新”获取最新版本后重试。",
      );
    else toast(error.message);
  } finally {
    state.monBusy = "";
    render();
  }
}
async function monReload() {
  await readSection("monitoring", sectionReads.monitoring);
}
// Confirmation dialog runner: errors stay inside the dialog, 409 asks for a refresh.
async function monConfirmed(work) {
  await busy(async () => {
    try {
      await work();
    } catch (error) {
      if (error.code === "REVISION_CONFLICT")
        throw Error("版本冲突：配置已被修改，请关闭对话框并刷新后重试。");
      throw error;
    }
  });
}

function monitoringPage() {
  const data = state.mon;
  const head = (actions = "") =>
    heading(
      "硬件监控",
      "管理供电框与交换机 BMC 的采集端点、凭据，并下发到 health 服务。",
      actions,
    );
  if (!data)
    return head() + '<div class="live-empty">正在读取硬件监控配置…</div>';
  const tabs = [
    ["endpoints", "端点"],
    ["credentials", "凭据"],
    ["status", "采集状态"],
    ["release", "版本与接入"],
  ];
  const body = {
    endpoints: monEndpointsPanel,
    credentials: monCredentialsPanel,
    status: monStatusPanel,
    release: monReleasePanel,
  }[state.monTab](data);
  return (
    head(
      button("刷新", "mon-refresh", false, state.monBusy ? "disabled" : "") +
        badge(
          data.enabled ? "监控已启用" : "监控未启用",
          data.enabled ? "green" : "gray",
        ),
    ) +
    (data.drift?.detected ? monDriftNotice(data) : "") +
    (state.monBusy
      ? `<div class="nico-notice" role="status"><strong>${esc(state.monBusy)}</strong><span>请勿关闭页面，操作可能持续约 90 秒。</span></div>`
      : "") +
    `<div class="nico-tabs" role="tablist" aria-label="硬件监控视图">${tabs.map(([id, label]) => `<button role="tab" aria-selected="${state.monTab === id}" class="${state.monTab === id ? "active" : ""}" data-live="mon-tab" data-tab="${id}">${label}</button>`).join("")}</div><div role="tabpanel">${body}</div>`
  );
}

function monDriftNotice(data) {
  return `<div class="nico-notice" role="alert"><strong>集群配置已被外部修改，需重新下发</strong><span>${esc(data.drift.reason || "health 的实际配置与已下发版本不一致。")}</span><div>${button("重新下发", "mon-apply", true, state.monBusy ? "disabled" : "")}</div></div>`;
}

function monEndpointStatus(row) {
  const items = state.monStatus?.endpoints || [];
  const hit =
    items.find((s) => row.id && s.id === row.id) ||
    items.find(
      (s) => s.ip === row.ip && (!row.mac || !s.mac || s.mac === row.mac),
    );
  return hit
    ? monBadge(monStates, hit.state)
    : '<span class="live-small">未下发</span>';
}

function monRowErrors(row) {
  return state.monErrors.filter((e) => row.id && e.id === row.id);
}

function monEndpointsPanel(data) {
  const dis = state.monBusy ? "disabled" : "";
  const profiles = [
    ["", "请选择"],
    ...(data.profiles || []).map((p) => [p.name, p.name]),
  ];
  const text = (i, field, value, extra = "") =>
    `<input class="input" value="${esc(value)}" data-mon-row="${i}" data-mon-field="${field}" aria-label="${esc(monFields[field])}" autocomplete="off" ${extra} ${dis}>`;
  const rows = state.monDraft.map((r, i) => {
    const errs = monRowErrors(r);
    const options = profiles.some(([v]) => v === r.credentials_profile)
      ? profiles
      : [...profiles, [r.credentials_profile, r.credentials_profile]];
    return `<tr><td><select class="input" data-mon-row="${i}" data-mon-field="kind" aria-label="类型" ${dis}>${Object.entries(
      monKinds,
    )
      .map(
        ([v, n]) =>
          `<option value="${v}" ${r.kind === v ? "selected" : ""}>${n}</option>`,
      )
      .join(
        "",
      )}</select></td><td>${text(i, "ip", r.ip, 'placeholder="192.0.2.10"')}</td><td>${text(i, "port", r.port, 'inputmode="numeric" placeholder="443"')}</td><td>${text(i, "mac", r.mac, 'placeholder="02:00:00:00:00:01"')}</td><td>${text(i, "serial", r.serial)}</td><td>${text(i, "rack_id", r.rack_id)}</td><td><select class="input" data-mon-row="${i}" data-mon-field="credentials_profile" aria-label="凭据 profile" ${dis}>${options.map(([v, n]) => `<option value="${esc(v)}" ${r.credentials_profile === v ? "selected" : ""}>${esc(n)}</option>`).join("")}</select></td><td>${monEndpointStatus(r)}</td><td>${errs.length ? `<div class="live-error" role="alert">${errs.map((e) => esc(`${monFields[e.field] || e.field || "整行"}：${e.message}`)).join("<br>")}</div>` : ""}${button("删除", "mon-del", false, `data-row="${i}" ${dis}`)}</td></tr>`;
  });
  const stray = state.monErrors.filter(
    (e) => !state.monDraft.some((r) => monRowErrors(r).includes(e)),
  );
  return `<section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">采集端点</span><h2>供电框与交换机 BMC</h2></div><div class="live-tools">${button("新增端点", "mon-add", false, dis)}${button("从设备管理导入", "mon-import-eq", false, dis)}${button("CSV 粘贴导入", "mon-import-csv", false, dis)}</div></header>${state.monDirty ? '<div class="live-note live-warning">有未保存的修改。保存草稿不会影响 health，需“下发到 health”才会生效。</div>' : ""}${table(["类型", "IP", "端口", "MAC", "SN", "机柜", "凭据 profile", "采集状态", "校验 / 操作"], rows)}${stray.length ? `<div class="live-error" role="alert">${stray.map((e) => esc(`${e.id || ""} ${monFields[e.field] || e.field || ""}：${e.message}`)).join("<br>")}</div>` : ""}<div class="nico-form-actions">${button("保存草稿", "mon-save", false, dis)}${button("预览变更", "mon-preview", false, dis)}${button("下发到 health", "mon-apply", true, dis)}</div><p class="site-panel-note">下发会滚动重启 health Pod，采集将短暂中断（约 90 秒）。IP 示例 192.0.2.x、MAC 示例 02:00:00:00:00:xx。</p></section>${monPreviewPanel()}`;
}

function monChangeItem(x) {
  if (typeof x !== "object" || x === null) return esc(x);
  const { id, ip, mac, fields, ...rest } = x;
  const label = [ip, mac].filter(Boolean).join(" / ") || id || "";
  const names = (fields || []).map((f) => monFields[f] || f).join("、");
  const extra = names
    ? `变更字段：${names}`
    : Object.keys(rest).length
      ? JSON.stringify(rest)
      : "";
  return `${esc(label)}${extra ? ` <span class="live-small">${esc(extra)}</span>` : ""}`;
}
function monPreviewPanel() {
  const p = state.monPreview;
  if (!p) return "";
  const list = (title, items) =>
    `<div><strong>${title}（${(items || []).length}）</strong>${(items || []).length ? `<ul>${items.map((x) => `<li>${monChangeItem(x)}</li>`).join("")}</ul>` : '<p class="live-small">无</p>'}</div>`;
  return `<section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">预览结果</span><h2>变更预览</h2></div>${badge(p.valid ? "校验通过" : "存在错误", p.valid ? "green" : "red")}</header>${p.valid ? `<div class="live-grid">${list("新增", p.changes?.added)}${list("移除", p.changes?.removed)}${list("修改", p.changes?.modified)}</div><div class="live-note ${p.restart_required ? "live-warning" : ""}">${p.restart_required ? "下发时需要滚动重启 health Pod。" : "下发时无需重启 health Pod。"}</div>${p.managed_env ? `<details><summary>将写入的受管环境变量</summary><pre class="live-code">${esc(JSON.stringify(p.managed_env, null, 2))}</pre></details>` : ""}` : '<p class="live-small">请按行内提示修正后重新预览。</p>'}</section>`;
}

function monCredentialsPanel(data) {
  const dis = state.monBusy ? "disabled" : "";
  const rows = (data.profiles || []).map(
    (p) =>
      `<tr><td>${esc(p.name)}</td><td>${esc(p.username || "—")}</td><td>${badge(p.credential_present ? "已设置" : "未设置", p.credential_present ? "green" : "amber")}</td><td>${button("更新", "mon-cred-edit", false, `data-name="${esc(p.name)}" data-user="${esc(p.username || "")}" ${dis}`)} ${button("删除", "mon-cred-del", false, `data-name="${esc(p.name)}" ${dis}`)}</td></tr>`,
  );
  return `<div class="nico-config-layout"><section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">凭据 profile</span><h2>BMC 凭据</h2></div></header>${table(["名称", "用户名", "密码", "操作"], rows)}<p class="site-panel-note">凭据修改约 60 秒内生效，无需重启 health。被端点引用的 profile 无法删除。</p></section><aside class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">新增 / 更新</span><h2>设置凭据</h2></div></header><form class="live-form" id="mon-cred-form" autocomplete="off">${inputField("mon-cred-name", "profile 名称", state.monCred.name, 'maxlength="63" placeholder="shelf-default"')}${inputField("mon-cred-user", "用户名", state.monCred.username)}<label>密码<input class="input" id="mon-cred-password" type="password" autocomplete="new-password" ${dis}></label><p class="live-small">密码仅提交到集群 Secret，提交后立即清空，不会在页面回显。更新已有 profile 时必须重新输入密码。</p><div class="nico-form-actions">${button("保存凭据", "mon-cred-save", true, dis)}</div></form></aside></div>`;
}

function monStatusPanel() {
  const s = state.monStatus;
  if (!s)
    return `<div class="live-empty">${esc(state.monStatusError || "正在读取采集状态…")}</div>`;
  const h = s.health || {};
  const rows = (s.endpoints || []).map(
    (e) =>
      `<tr><td><span class="live-code">${esc(e.ip)}</span><span class="live-small">${esc(e.id || "")}</span></td><td><span class="live-code">${esc(e.mac || "—")}</span></td><td>${monBadge(monStates, e.state)}</td><td>${esc(e.detail || "—")}</td><td>${e.metric_samples ?? "—"}</td></tr>`,
  );
  return `<section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">health 服务</span><h2>采集状态</h2></div><div class="live-tools">${badge(h.reachable ? "可达" : "不可达", h.reachable ? "green" : "red")}</div></header>${state.monStatusError ? `<div class="live-error" role="alert">${esc(state.monStatusError)}</div>` : ""}${defs(
    [
      ["可达性", h.reachable ? "health 可访问" : "health 不可达"],
      ["就绪副本", esc(h.ready_replicas ?? "—")],
      ["说明", esc(h.message || "—")],
      ["检查时间", monTime(s.checked_at)],
    ],
  )}${table(["端点", "MAC", "状态", "详情", "指标样本数"], rows)}<p class="site-panel-note">本页每 30 秒自动刷新。ok 采集正常；failing 采集失败；pending 等待首轮采集；unknown 未知。</p></section>`;
}

function monPromTexts() {
  const t = state.mon.target || {};
  const host = `${t.service || "<service>"}.${t.namespace || "<namespace>"}.svc`;
  const port = (state.monPort ?? monPort(t)) || "<port>";
  return {
    url: `http://${host}:${port}/telemetry`,
    sm: `apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: pxeye-hardware-health
  namespace: monitoring
  labels:
    # 按 Prometheus 实际的 serviceMonitorSelector 调整
    prometheus: nico-monitoring
spec:
  namespaceSelector:
    matchNames:
      - ${t.namespace || "<namespace>"}
  selector:
    matchLabels:
      # 与 NICo hardware-health Service 的标签一致；按实际 Service 标签调整
      app.kubernetes.io/metrics: ${t.service || "<service>"}
  endpoints:
    - port: metrics   # 与 Service 端口名一致
      path: /telemetry
      scheme: http
      interval: 30s
      scrapeTimeout: 25s`,
    scrape: `- job_name: pxeye-hardware-health
  metrics_path: /telemetry
  scrape_interval: 60s
  static_configs:
    - targets: ["${host}:${port}"]`,
  };
}

function monReleasePanel(data) {
  const dis = state.monBusy ? "disabled" : "";
  const t = data.target || {},
    a = data.applied,
    texts = monPromTexts();
  const history = (data.history || []).map(
    (h) =>
      `<tr><td>${esc(h.revision)}${h.revision === data.revision ? ' <span class="live-small">当前草稿</span>' : ""}</td><td>${monTime(h.applied_at)}</td><td>${esc(h.actor || "—")}</td><td>${h.endpoint_count ?? "—"}</td><td>${monBadge(monRunStates, h.status)}</td><td>${a && h.revision === a.revision ? '<span class="live-small">当前版本</span>' : h.status !== "applied" ? "—" : button("回滚", "mon-rollback", false, `data-revision="${esc(h.revision)}" ${dis}`)}</td></tr>`,
  );
  const block = (id, title, text) =>
    `<div><div class="nico-values-header"><strong>${title}</strong>${button("复制", "mon-copy", false, `data-target="${id}"`)}</div><pre class="live-code" id="${id}">${esc(text)}</pre></div>`;
  const dashboards = (data.dashboards || []).map(
    (d) =>
      `<tr><td>${esc(d.title || d.name)}</td><td>${esc({ zh: "中文", "zh-CN": "中文", en: "English" }[d.language] || d.language || "—")}</td><td><a class="button" href="${esc(d.url)}" download>下载</a></td></tr>`,
  );
  return `<section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">下发目标</span><h2>当前接入</h2></div><div class="live-tools">${button("停用监控", "mon-disable", false, dis)}</div></header>${defs(
    [
      ["命名空间", `<span class="live-code">${esc(t.namespace || "—")}</span>`],
      [
        "Deployment",
        `<span class="live-code">${esc(t.deployment || "—")}</span>`,
      ],
      ["Service", `<span class="live-code">${esc(t.service || "—")}</span>`],
      ["Secret", `<span class="live-code">${esc(t.secret || "—")}</span>`],
      [
        "挂载路径",
        `<span class="live-code">${esc(t.mount_path || "—")}</span>`,
      ],
      ["草稿版本", esc(data.revision ?? "—")],
      [
        "上次下发",
        a
          ? `${monBadge(monRunStates, a.status)} 版本 ${esc(a.revision)} · ${monTime(a.applied_at)} · ${esc(a.actor || "—")}${a.message ? `<br><span class="live-small">${esc(a.message)}</span>` : ""}`
          : "尚未下发",
      ],
    ],
  )}<p class="site-panel-note">“停用监控”会恢复 health 的原始配置，并滚动重启 health Pod。</p></section><section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">历史版本</span><h2>下发记录</h2></div></header>${table(["版本", "时间", "操作人", "端点数", "结果", "操作"], history)}</section><section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">Prometheus 对接</span><h2>抓取指标</h2></div></header><div class="live-form">${inputField("mon-port", "Service 端口（默认取自下发目标，可按实际 Service 调整）", state.monPort ?? monPort(t), 'inputmode="numeric"')}</div>${block("mon-prom-url", "抓取地址", texts.url)}${block("mon-prom-sm", "ServiceMonitor 示例", texts.sm)}${block("mon-prom-scrape", "scrape_config 示例", texts.scrape)}</section><section class="site-panel"><header class="site-panel-header"><div><span class="site-eyebrow">Grafana</span><h2>看板下载</h2></div></header>${table(["看板", "语言", "下载"], dashboards)}</section>`;
}

// ---- dialogs ----

function monConfirmDialog(kind, extra = {}) {
  const spec = {
    apply: {
      title: "下发到 health",
      sub: "写入配置并滚动重启 health Pod",
      note: "将把已保存的草稿写入集群并滚动重启 health Pod，采集会短暂中断（约 90 秒）。",
      button: "确认下发",
    },
    disable: {
      title: "停用监控",
      sub: "恢复 health 原始配置",
      note: "将移除受管的端点配置，恢复 health 原始配置并滚动重启 health Pod，硬件指标采集停止。",
      button: "确认停用",
    },
    rollback: {
      title: "回滚版本",
      sub: `回滚到版本 ${extra.revision}`,
      note: `将把 health 配置回滚到版本 ${extra.revision}，并滚动重启 health Pod，采集会短暂中断。`,
      button: "确认回滚",
    },
  }[kind];
  state.wizard = { resource: "monitoring-confirm", kind, ...extra };
  modal(
    spec.title,
    spec.sub,
    `<div class="live-form"><div class="live-note live-warning">${esc(spec.note)}</div><label class="live-check"><input type="checkbox" id="mon-confirm-check">我已了解上述影响，确认继续。</label><div id="resource-error" class="live-error" role="alert"></div></div>`,
    button("取消", "close") + button(spec.button, "mon-confirm", true),
  );
}

async function monConfirmRun() {
  const w = state.wizard;
  if (!$("#mon-confirm-check")?.checked) throw Error("请先勾选确认。");
  await monConfirmed(async () => {
    const base = { expected_revision: state.mon.revision };
    let result;
    if (w.kind === "apply")
      result = await api("/api/monitoring/apply", {
        ...base,
        confirmation: "apply",
      });
    else if (w.kind === "disable")
      result = await api("/api/monitoring/disable", {
        ...base,
        confirmation: "disable",
      });
    else if (w.kind === "rollback")
      result = await api("/api/monitoring/rollback", {
        revision: w.revision,
        ...base,
        confirmation: "rollback",
      });
    else if (w.kind === "cred-delete") {
      if ($("#mon-cred-confirm").value.trim() !== w.name)
        throw Error("请输入 profile 名称以确认删除。");
      result = await api("/api/monitoring/credentials", {
        name: w.name,
        delete: true,
        confirmation: "credentials",
      });
    }
    close();
    state.monDirty = false;
    state.monPreview = null;
    await monReload();
    toast(result?.result?.message || "操作已完成。");
  });
}

function monCredDeleteDialog(name) {
  state.wizard = { resource: "monitoring-confirm", kind: "cred-delete", name };
  modal(
    "删除凭据",
    name,
    `<div class="live-form"><div class="live-note live-warning">将从集群 Secret 删除此 profile。被端点引用时会被拒绝。</div><label for="mon-cred-confirm">输入 profile 名称确认<input class="input" id="mon-cred-confirm" autocomplete="off" placeholder="${esc(name)}"></label><div id="resource-error" class="live-error" role="alert"></div></div>`,
    button("取消", "close") + button("确认删除", "mon-confirm", true),
  );
}

function monCsvDialog() {
  state.wizard = { resource: "monitoring-csv" };
  modal(
    "CSV 粘贴导入",
    "列：kind,ip,port,mac,serial,rack_id,credentials_profile",
    `<div class="live-form"><label for="mon-csv-text">CSV 内容（可含表头行）<textarea class="input" id="mon-csv-text" rows="8" spellcheck="false" placeholder="power_shelf,192.0.2.10,443,02:00:00:00:00:01,SN-EXAMPLE-1,rack-1,shelf-default"></textarea></label><p class="live-small">kind 取 power_shelf 或 switch_bmc。导入后追加到当前草稿，需保存后才会持久化。</p><div id="resource-error" class="live-error" role="alert"></div></div>`,
    button("取消", "close") + button("导入", "mon-csv-apply", true),
  );
}
function monCsvApply() {
  const lines = $("#mon-csv-text")
    .value.split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  const rows = [];
  lines.forEach((line, i) => {
    const c = line.split(",").map((x) => x.trim());
    if (i === 0 && c[0].toLowerCase() === "kind") return;
    if (!monKinds[c[0]])
      throw Error(`第 ${i + 1} 行：kind 必须是 power_shelf 或 switch_bmc。`);
    rows.push(
      monNormalize({
        kind: c[0],
        ip: c[1] || "",
        port: c[2] || "",
        mac: c[3] || "",
        serial: c[4] || "",
        rack_id: c[5] || "",
        credentials_profile: c[6] || "",
      }),
    );
  });
  if (!rows.length) throw Error("没有可导入的行。");
  monAppend(rows);
}
function monAppend(rows) {
  state.monDraft.push(...rows);
  state.monDirty = true;
  state.monPreview = null;
  close();
  render();
  toast(`已加入 ${rows.length} 个端点到草稿，请保存。`);
}

async function monEquipmentDialog() {
  let items;
  try {
    items = (await api("/api/equipment")).devices || [];
  } catch (error) {
    toast("Core 未连接，无法读取设备管理数据，请手工录入或使用 CSV 导入。");
    return;
  }
  const candidates = [];
  for (const d of items) {
    const kind =
      d.kind === "power_shelf"
        ? "power_shelf"
        : d.kind === "switch"
          ? "switch_bmc"
          : "";
    if (!kind) continue;
    const port = (d.ports || []).find(
      (p) =>
        ["pmc", "switch_bmc"].includes(p.role) &&
        (p.mac_address || equipmentPortAddress(p)),
    );
    const ip = port ? equipmentPortAddress(port) : "";
    const mac = port?.mac_address || "";
    const exists = state.monDraft.some(
      (r) =>
        (ip && r.ip === ip) ||
        (mac && r.mac.toLowerCase() === mac.toLowerCase()),
    );
    candidates.push({
      kind,
      ip,
      mac,
      serial: d.serial || "",
      rack_id: d.rack_id || "",
      name: d.name,
      exists,
    });
  }
  state.monImportCandidates = candidates;
  state.wizard = { resource: "monitoring-import" };
  const rows = candidates.map(
    (c, i) =>
      `<tr><td><input type="checkbox" name="mon-import" value="${i}" ${c.exists || (!c.ip && !c.mac) ? "disabled" : "checked"} aria-label="选择 ${esc(c.serial)}"></td><td>${esc(monKinds[c.kind])}</td><td><span class="live-code">${esc(c.ip || "—")}</span></td><td><span class="live-code">${esc(c.mac || "—")}</span></td><td>${esc(c.serial || "—")}</td><td>${esc(c.rack_id || "—")}${c.exists ? '<span class="live-small">已在草稿中</span>' : !c.ip && !c.mac ? '<span class="live-small">无 BMC 地址</span>' : ""}</td></tr>`,
  );
  modal(
    "从设备管理导入",
    "读取电源框与交换机的 BMC IP、BMC MAC、SN 和机柜",
    `<div class="live-form">${table(["", "类型", "BMC IP", "BMC MAC", "SN", "机柜"], rows)}<p class="live-small">端口和凭据 profile 需导入后在表格中补充。</p><div id="resource-error" class="live-error" role="alert"></div></div>`,
    button("取消", "close") + button("加入草稿", "mon-eq-apply", true),
  );
}

// ---- events ----

registerActions(
  "monitoring.js",
  [
    "mon-tab",
    "mon-refresh",
    "mon-add",
    "mon-del",
    "mon-import-eq",
    "mon-import-csv",
    "mon-eq-apply",
    "mon-csv-apply",
    "mon-save",
    "mon-preview",
    "mon-apply",
    "mon-disable",
    "mon-rollback",
    "mon-confirm",
    "mon-cred-edit",
    "mon-cred-del",
    "mon-cred-save",
    "mon-copy",
  ],
  async (event) => {
    const target = event.target.closest("[data-live]"),
      action = target.dataset.live;
    if (action === "mon-tab") {
      state.monTab = target.dataset.tab;
      render();
      if (state.monTab === "status") await monReload();
    } else if (action === "mon-refresh") {
      if (state.monDirty && !confirm("刷新将丢弃未保存的草稿修改，是否继续？"))
        return;
      state.monDirty = false;
      state.monPreview = null;
      await monReload();
    } else if (action === "mon-add") {
      state.monDraft.push(monEmptyRow());
      state.monDirty = true;
      render();
    } else if (action === "mon-del") {
      state.monDraft.splice(Number(target.dataset.row), 1);
      state.monDirty = true;
      state.monPreview = null;
      render();
    } else if (action === "mon-import-eq") await monEquipmentDialog();
    else if (action === "mon-import-csv") monCsvDialog();
    else if (action === "mon-eq-apply") {
      const picked = [
        ...document.querySelectorAll('input[name="mon-import"]:checked'),
      ].map((x) => state.monImportCandidates[Number(x.value)]);
      if (!picked.length) return toast("请至少勾选一台设备。");
      monAppend(
        picked.map((c) =>
          monNormalize({
            kind: c.kind,
            ip: c.ip,
            mac: c.mac,
            serial: c.serial,
            rack_id: c.rack_id,
          }),
        ),
      );
    } else if (action === "mon-csv-apply") {
      try {
        monCsvApply();
      } catch (error) {
        $("#resource-error").textContent = error.message;
      }
    } else if (action === "mon-save")
      await monAct("正在保存草稿…", async () => {
        await api("/api/monitoring/save", {
          endpoints: monPayload(),
          expected_revision: state.mon.revision,
        });
        state.monDirty = false;
        state.monPreview = null;
        await monReload();
        toast("草稿已保存，尚未下发到 health。");
      });
    else if (action === "mon-preview")
      await monAct("正在校验并预览变更…", async () => {
        const result = await api("/api/monitoring/preview", {
          endpoints: monPayload(),
          expected_revision: state.mon.revision,
        });
        state.monPreview = result;
        state.monErrors = result.errors || [];
        toast(result.valid ? "预览完成。" : "校验未通过，请按提示修正。");
      });
    else if (action === "mon-apply") {
      if (state.monDirty)
        return toast("草稿有未保存的修改，请先保存草稿再下发。");
      monConfirmDialog("apply");
    } else if (action === "mon-disable") monConfirmDialog("disable");
    else if (action === "mon-rollback")
      monConfirmDialog("rollback", {
        revision: Number(target.dataset.revision),
      });
    else if (action === "mon-confirm") {
      const w = state.wizard;
      const label = {
        apply: "正在下发并等待 health 重启…",
        disable: "正在停用监控…",
        rollback: "正在回滚…",
      }[w.kind];
      if (label) state.monBusy = label;
      try {
        await monConfirmRun();
      } finally {
        state.monBusy = "";
        if (!state.wizard) render();
      }
    } else if (action === "mon-cred-edit") {
      state.monCred = {
        name: target.dataset.name,
        username: target.dataset.user,
      };
      render();
      $("#mon-cred-password")?.focus();
    } else if (action === "mon-cred-del")
      monCredDeleteDialog(target.dataset.name);
    else if (action === "mon-cred-save") {
      const passwordInput = $("#mon-cred-password"),
        password = passwordInput.value,
        { name, username } = state.monCred;
      passwordInput.value = "";
      if (!name.trim() || !username.trim() || !password)
        return toast("请填写 profile 名称、用户名和密码。");
      await monAct("正在写入集群 Secret…", async () => {
        const result = await api("/api/monitoring/credentials", {
          name: name.trim(),
          username: username.trim(),
          password,
          confirmation: "credentials",
        });
        state.monCred = { name: "", username: "" };
        await monReload();
        toast(result?.result?.message || "凭据已保存。");
      });
    } else if (action === "mon-copy") {
      const text =
        document.getElementById(target.dataset.target)?.textContent || "";
      try {
        await navigator.clipboard.writeText(text);
        toast("已复制。");
      } catch {
        toast("浏览器不允许自动复制，请手动选择文本。");
      }
    }
  },
);

observeUI("input", "monitoring.js", (event) => {
  const el = event.target;
  if (el.dataset?.monRow !== undefined) {
    state.monDraft[Number(el.dataset.monRow)][el.dataset.monField] = el.value;
    state.monDirty = true;
    state.monPreview = null;
  } else if (el.id === "mon-cred-name") state.monCred.name = el.value;
  else if (el.id === "mon-cred-user") state.monCred.username = el.value;
  else if (el.id === "mon-port") {
    state.monPort = el.value.trim();
    const t = monPromTexts();
    for (const [id, key] of [
      ["mon-prom-url", "url"],
      ["mon-prom-sm", "sm"],
      ["mon-prom-scrape", "scrape"],
    ]) {
      const node = document.getElementById(id);
      if (node) node.textContent = t[key];
    }
  }
});
observeUI("change", "monitoring.js", (event) => {
  const el = event.target;
  if (el.tagName === "SELECT" && el.dataset?.monRow !== undefined) {
    state.monDraft[Number(el.dataset.monRow)][el.dataset.monField] = el.value;
    state.monDirty = true;
    state.monPreview = null;
  }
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
      state.monTab !== "status" ||
      document.visibilityState !== "visible"
    )
      return;
    monPolling = true;
    try {
      try {
        state.monStatus = await api("/api/monitoring/status");
        state.monStatusError = "";
      } catch (error) {
        state.monStatusError = error.message;
      }
      if (
        state.page === "monitoring" &&
        state.monTab === "status" &&
        !state.wizard
      )
        render();
    } finally {
      monPolling = false;
    }
  },
  30000,
);
