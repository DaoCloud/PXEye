"use strict";
// HTTP install mode: register servers into the PXEye-local inventory. Reuses the console's
// list, dialog, confirmation and toast primitives; nothing here talks to NICo.
state.localInventory = null;
sectionReads.localInventory = async () => {
  state.localInventory = await api("/api/local-inventory");
};
const liError = () =>
  '<div id="resource-error" class="live-error" role="alert"></div>';
const liPlanCell = (d) => {
  const p = d.plan || {};
  if (!p.exists) return badge("无规划", "gray");
  if (!p.saved)
    return (
      badge("草稿", "amber") +
      '<span class="live-small">请补全后再创建装机任务</span>'
    );
  return p.missing?.length
    ? badge("待补全", "amber") +
        `<span class="live-small">${esc(p.missing.join("、"))}</span>`
    : badge("已规划", "green");
};
function localInventoryPage() {
  const data = state.localInventory;
  const rows = (data?.devices || []).map((d) => {
    const busyTask = d.active_task;
    return `<tr><td><strong>${esc(d.serial)}</strong><span class="live-small">${esc([d.manufacturer, d.model].filter(Boolean).join(" · ") || "机型未回报")}</span></td><td>${bmcLink(d.bmc_ip)}<span class="live-small live-code">${esc(d.bmc_mac)}</span></td><td><span class="live-code">${esc(d.redfish_system)}</span><span class="live-small">${esc(d.architecture || "架构未回报")}</span></td><td>${when(d.registered_at || d.updated_at)}<span class="live-small">${esc(d.registered_by || "—")}</span></td><td>${liPlanCell(d)}${busyTask ? badge("任务 " + busyTask.status, "amber") + `<span class="live-small">${esc(busyTask.id)}</span>` : ""}</td><td><div class="live-tools">${state.readiness?.business_available ? button("设备规划", "local-inventory-goto-plan", false, `data-serial="${esc(d.serial)}"`) : ""}${button("删除登记", "local-inventory-remove", false, `data-serial="${esc(d.serial)}"${busyTask ? ' disabled title="有未结束任务，不能删除"' : ""}`)}</div></td></tr>`;
  });
  return (
    heading(
      "设备登记",
      "HTTP 引导装机模式：把要装机的服务器登记到 PXEye 本地设备清单。只读取 BMC 身份，不写入 NICo，也不修改 BMC。",
      button("刷新数据", "local-inventory-refresh") +
        button("登记设备", "local-inventory-new", true),
    ) +
    (data
      ? table(
          [
            "序列号 / 机型",
            "BMC 地址 / MAC",
            "Redfish System / 架构",
            "登记时间 / 登记人",
            "设备规划 / 任务",
            "操作",
          ],
          rows,
        )
      : '<div class="live-empty">正在读取本地设备清单…</div>') +
    '<div class="live-note">登记后会生成设备规划草稿；主机名、系统盘、安装方案、主启动 MAC 和静态网络需在「设备管理 → 纳管设备 → 系统配置」补全，之后才能在安装任务中选择。' +
    (state.readiness?.business_available
      ? ""
      : " 当前站点未连接 Core，设备管理与安装任务页暂不可用，连接后再继续规划。") +
    "</div>"
  );
}
function localInventoryDialog() {
  state.wizard = { resource: "local-inventory-identify" };
  modal(
    "登记设备",
    "输入 BMC 地址与账号，只读读取设备身份",
    `<div class="live-form">${inputField("li-ip", "BMC 地址（IPv4）", "", 'maxlength="15" autocomplete="off" placeholder="例如 192.0.2.10"')}${inputField("li-user", "BMC 用户名", "", 'maxlength="64" autocomplete="off"')}${inputField("li-password", "BMC 口令", "", 'type="password" maxlength="128" autocomplete="off"')}${inputField("li-serial", "预期序列号（可选，读到的不一致时拒绝）", "", 'maxlength="128" autocomplete="off"')}<p class="live-small">仅向 BMC 发送只读请求。口令只在读取与确认登记之间保存在服务端内存（15 分钟），登记后写入服务端权限受限的凭据文件，不会显示在页面、日志或事件中。</p>${liError()}</div>`,
    button("取消", "close") +
      button("读取设备信息", "local-inventory-identify", true),
  );
}
async function localInventoryIdentify() {
  return busy(async () => {
    const body = {
      bmc_ip: $("#li-ip").value.trim(),
      username: $("#li-user").value,
      password: $("#li-password").value,
    };
    const expected = $("#li-serial").value.trim();
    if (expected) body.expected_serial = expected;
    $("#li-password").value = ""; // the typed口令 never stays in the page
    let result;
    try {
      result = await api("/api/local-inventory/identify", body);
    } finally {
      body.password = "";
    }
    localInventoryConfirm(result);
  });
}
function localInventoryConfirm(r) {
  const i = r.identity,
    ex = r.existing || {},
    blocked = Boolean(ex.active_task || r.conflict);
  state.wizard = { resource: "local-inventory-confirm", proof: r };
  const mac =
    i.bmc_mac_candidates.length === 1
      ? `<span class="live-code">${esc(i.bmc_mac)}</span>`
      : `${selectField("li-bmc-mac", "选择 BMC MAC", [["", "请选择"], ...i.bmc_mac_candidates.map((m) => [m, m])], "")}<span class="live-small">BMC 的 Manager 报告了多个网口，请选择实际用于管理的 MAC。</span>`;
  const nics = table(
    ["主机网口 MAC", "名称 / 型号", "PCIe 地址"],
    i.host_nics.map(
      (n) =>
        `<tr><td class="live-code">${esc(n.mac_address)}</td><td>${esc([n.name, n.model, n.vendor].filter(Boolean).join(" · ") || "—")}</td><td>${esc(n.pci_address || "—")}</td></tr>`,
    ),
  );
  modal(
    "确认登记",
    "核对读取到的设备身份",
    (ex.active_task
      ? `<div class="live-error" role="alert">此设备有未结束的任务（${esc(ex.active_task.id)}），不能重新登记。</div>`
      : "") +
      (r.conflict
        ? `<div class="live-error" role="alert">${esc(r.conflict.field)}已被序列号 ${esc(r.conflict.serial)} 的设备登记，不能重复使用。</div>`
        : "") +
      (ex.registered && !ex.active_task
        ? `<div class="live-note live-warning">此设备已于 ${esc(when(ex.registered_at))} 登记。继续将用本次读取结果覆盖登记信息与 BMC 凭据。<label class="live-check"><input id="li-overwrite" type="checkbox">确认覆盖已有登记</label></div>`
        : "") +
      defs([
        ["序列号", esc(i.serial)],
        ["机型 / 厂商", esc([i.manufacturer, i.model].filter(Boolean).join(" · ") || "未回报")],
        ["BMC 地址", esc(i.bmc_ip)],
        ["BMC MAC", mac],
        ["Redfish System", `<span class="live-code">${esc(i.system_path)}</span>`],
        ["电源状态", esc(i.power_state || "未回报")],
        ["架构", esc(i.architecture || "未回报") + (i.cpu_models.length ? `<span class="live-small">${esc(i.cpu_models.join(" / "))}</span>` : "")],
      ]) +
      `<section class="subsection"><h3>主机网口</h3>${nics}</section>` +
      `<div class="live-note">${ex.plan?.exists ? "此设备已有设备规划，登记后保留不覆盖。" : "登记后自动生成设备规划草稿（序列号、BMC 地址与 MAC、主机网口 MAC）；主启动 MAC、主机名、系统盘、方案和静态网络由你在设备规划中填写。"} 读取结果 15 分钟内有效。</div>` +
      `<div class="live-form"><label class="live-check"><input id="li-confirm" type="checkbox">我已核对以上身份，确认登记到 PXEye 本地设备清单（不写入 NICo）。</label>${liError()}</div>`,
    button("重新读取", "local-inventory-new") +
      button("确认登记", "local-inventory-register", true, blocked ? "disabled" : ""),
  );
}
async function localInventoryRegister() {
  const w = state.wizard;
  if (w?.resource !== "local-inventory-confirm") return;
  return busy(async () => {
    if (!$("#li-confirm").checked) throw Error("请先勾选确认。");
    const body = { proof_id: w.proof.proof_id, confirm: true };
    const select = $("#li-bmc-mac");
    if (select) {
      if (!select.value) throw Error("请选择 BMC MAC。");
      body.bmc_mac = select.value;
    }
    if ($("#li-overwrite")) body.overwrite = $("#li-overwrite").checked;
    const result = await api("/api/local-inventory/register", body);
    await readSection("localInventory", sectionReads.localInventory);
    render();
    localInventoryDone(result);
  });
}
function localInventoryDone(r) {
  const canPlan = Boolean(state.readiness?.business_available);
  state.wizard = { resource: "local-inventory-done", serial: r.serial };
  modal(
    "登记完成",
    r.serial,
    `<div class="live-note">${esc(r.detail)}</div>` +
      (r.warnings || []).map((x) => `<div class="live-note live-warning">${esc(x)}</div>`).join("") +
      (canPlan
        ? '<p class="live-small">下一步：到「设备管理 → 纳管设备」找到此设备，点「系统配置」选择主启动 MAC、填写主机名、系统盘、方案和静态网络。</p>'
        : '<p class="live-small">当前站点未连接 Core，设备管理页暂不可用；连接后再到「设备管理 → 纳管设备 → 系统配置」补全规划。</p>'),
    button("关闭", "close") +
      button("前往设备规划", "local-inventory-goto-plan", true, `data-serial="${esc(r.serial)}"${canPlan ? "" : " disabled"}`),
  );
}
function localInventoryRemoveDialog(serial) {
  state.wizard = { resource: "local-inventory-remove", serial };
  modal(
    "删除登记",
    serial,
    `<div class="live-note live-warning">将删除此设备的本地登记和服务端 BMC 凭据文件；设备规划不会被改动，之后需重新登记才能创建装机任务。</div><div class="live-form"><label for="li-confirm-serial">输入设备序列号确认<input class="input" id="li-confirm-serial" autocomplete="off" placeholder="${esc(serial)}"></label>${liError()}</div>`,
    button("取消", "close") +
      button("确认删除", "local-inventory-remove-confirm", true),
  );
}
registerPage("localInventory", localInventoryPage);
registerActions(
  "local_inventory.js",
  [
    "local-inventory-refresh",
    "local-inventory-new",
    "local-inventory-identify",
    "local-inventory-register",
    "local-inventory-remove",
    "local-inventory-remove-confirm",
    "local-inventory-goto-plan",
  ],
  async (e) => {
    const el = e.target.closest("[data-live]");
    if (!el || el.disabled) return;
    switch (el.dataset.live) {
      case "local-inventory-refresh":
        await readSection("localInventory", sectionReads.localInventory);
        return render();
      case "local-inventory-new":
        return localInventoryDialog();
      case "local-inventory-identify":
        return await localInventoryIdentify();
      case "local-inventory-register":
        return await localInventoryRegister();
      case "local-inventory-remove":
        return localInventoryRemoveDialog(el.dataset.serial);
      case "local-inventory-remove-confirm":
        return await busy(async () => {
          const serial = state.wizard?.serial;
          const result = await api("/api/local-inventory/remove", {
            serial,
            confirm_serial: $("#li-confirm-serial").value.trim(),
          });
          close();
          await readSection("localInventory", sectionReads.localInventory);
          render();
          toast(result.detail);
        });
      case "local-inventory-goto-plan":
        close();
        state.deviceView = "managed";
        state.equipmentFilters.search = el.dataset.serial || "";
        return await navigate("devices");
    }
  },
);
