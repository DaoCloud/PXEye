"""HTTP-boot install strategy: PXEye serves boot files itself, NICo is never written.

``HttpInstaller`` runs inside the existing ``Executor`` (it reuses the executor's task state,
event log, SOL console, SSH acceptance and ``finish``) and keeps its own sub-state in
``task["http"]["state"]``.  Task stage names stay the existing ones (see ``STAGE``).

Safety rules enforced here:

* Every BMC/host write goes through ``ActionGateway`` (record before send, no replay of an
  unknown result).  A write needs the operator's explicit confirmation stored in the task
  (``impact_authorization``); a missing one is ``BLOCKED`` before any write.
* No ``PowerCycle``/``ForceOff``: only ``On`` and ``ForceRestart`` (budget 2 with a BIOS write,
  else 1).  If the one-time override was consumed without a shim request the override is
  rewritten and one second ``ForceRestart`` is allowed; after that the task needs attention.
* ``iso_param_fallback``: when grub.cfg carried ``iso-url=`` and kernel+initrd were served but
  no ISO request arrived within the window, one more pre-gate ``ForceRestart`` with ``url=``
  is allowed (its own budget; at most 3 pre-gate restarts per task).
* After the erase gate passes (``INSTALLING``) nothing is retried automatically.
* Secrets (claim/seed/erase tokens) are kept only in ``tasks/<id>/http/secrets.json`` (0600)
  and in the rendered seed; the task record and ledger only hold hashes.
"""

import copy
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import uuid
from urllib.parse import urlsplit

import yaml

from pxeye.common import atomic_json, digest, local_iso, sha
from pxeye.installation import boot_control, http_assess, http_boot_profile as profiles, http_receipt
from pxeye.installation import local_inventory
from pxeye.installation.install_events import canonical, event_key, freeze, observations
from pxeye.services import install_mode
from pxeye.services.action_gateway import ActionDenied, ActionUnknown, NotSent
from pxeye.services.os_library import ISO_PARAM_DEFAULT

# http sub-state -> existing UI stage
STAGE = {
    "PREFLIGHT": "preflight", "READY": "preflight", "ARMED": "configure",
    "BIOS_PREP": "boot", "WAIT_BIOS_EFFECTIVE": "boot", "OVERRIDE_SET": "boot",
    "REBOOT_SENT": "boot", "WAIT_SHIM": "pxe", "WAIT_KERNEL": "pxe", "INSTALLING": "install",
    "WAIT_REBOOT": "handoff", "WAIT_SSH": "firstboot", "VERIFYING": "firstboot",
    "RESTORING": "restore", "DONE": "completed",
}
ORDER = list(STAGE)
PRE_INSTALL = ("REBOOT_SENT", "WAIT_SHIM", "WAIT_KERNEL")
# ISO seed merge: PXEye owns these autoinstall keys outright.
AUTHORITATIVE = ("identity", "network", "storage", "ssh", "timezone")
# Extra pre-gate restart (own budget of 1) when a rendered ``iso-url=`` is not taken up by casper.
FALLBACK_PURPOSE = "iso_param_fallback"
ISO_PARAM_REASONS = {
    "detected": "initrd 探测确认 casper 支持 iso-url",
    "default": "默认（未探测到 iso-url 支持）",
    "forced_url": "OS 已设为强制 url=",
    "unavailable": "此 OS 已标记 iso-url 不可用",
}
ERASE_BODY_KEYS = {"task_id", "attempt", "nonce", "boot_id", "disk_serial", "seed_sha256"}


_RESTORE_LOCKS = {}


class HttpBlocked(RuntimeError):
    """A read-only precondition failed; nothing was written."""


class HttpAttention(RuntimeError):
    """Behaviour differs from the observed contract or a budget is spent; stop and keep site."""


# ---- seed merge ------------------------------------------------------------------------------
def _merge_plain(base, over):
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge_plain(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _merge_user_data(iso, px):
    out = _merge_plain(iso, {k: v for k, v in px.items() if k != "runcmd"})
    commands = list(iso.get("runcmd") or [])
    commands += [c for c in (px.get("runcmd") or []) if c not in commands]
    if commands:
        out["runcmd"] = commands
    return out


def merge_seed(iso_text, pxeye_text):
    """ISO ``nocloud/user-data`` is the base; PXEye's rendered user-data wins where it speaks.

    * identity/network/storage/ssh/timezone: replaced as a whole by PXEye's value (the ISO's
      layout/identity is never mixed with PXEye's explicit storage);
    * ``early-commands``: ISO's kept, PXEye's added (its observer stays first, so a refusal is
      still reported; the disk guard and erase gate run after, before any storage action);
    * ``late-commands``: ISO's first, PXEye's appended;
    * ``user-data``: recursive merge; ``runcmd`` keeps the ISO items (e.g. ``init_system.sh``)
      and appends PXEye's;  everything else: PXEye wins, ISO-only keys survive.
    Returns ``(text, summary)``.
    """
    iso = yaml.safe_load(iso_text) or {}
    px = yaml.safe_load(pxeye_text) or {}
    if not isinstance(iso, dict) or not isinstance(px, dict):
        raise ValueError("seed 不是有效的 cloud-config 映射。")
    iso_ai = iso.get("autoinstall") or {}
    px_ai = px["autoinstall"]
    if "storage" in iso_ai and "storage" not in px_ai:
        raise ValueError("ISO 自带存储布局，但 PXEye 配置未声明存储；拒绝使用 ISO 的擦盘范围。")
    merged_ai = copy.deepcopy(iso_ai)
    for key, value in px_ai.items():
        if key in AUTHORITATIVE:
            merged_ai[key] = copy.deepcopy(value)
        elif key == "early-commands":
            theirs = list(iso_ai.get(key) or [])
            merged_ai[key] = list(value[:1]) + theirs + list(value[1:])
        elif key == "late-commands":
            merged_ai[key] = list(iso_ai.get(key) or []) + list(value)
        elif key == "user-data":
            merged_ai[key] = _merge_user_data(iso_ai.get(key) or {}, value)
        elif isinstance(value, dict) and isinstance(iso_ai.get(key), dict):
            merged_ai[key] = _merge_plain(iso_ai[key], value)
        else:
            merged_ai[key] = copy.deepcopy(value)
    merged = _merge_plain({k: v for k, v in iso.items() if k != "autoinstall"}, {})
    merged = _merge_plain(merged, {k: v for k, v in px.items() if k != "autoinstall"})
    merged["autoinstall"] = merged_ai
    text = "#cloud-config\n" + yaml.safe_dump(merged, sort_keys=False, width=1000)
    summary = {
        "iso_early_commands": len(iso_ai.get("early-commands") or []),
        "iso_late_commands": len(iso_ai.get("late-commands") or []),
        "iso_runcmd": len((iso_ai.get("user-data") or {}).get("runcmd") or []),
        "iso_keys": sorted(k for k in iso_ai if k not in px_ai),
        "authoritative": [k for k in AUTHORITATIVE if k in px_ai],
        "iso_seed_sha256": hashlib.sha256(iso_text.encode()).hexdigest(),
    }
    return text, summary


# ---- erase gate: server side ------------------------------------------------------------------
def gate_path(adapter, task_id):
    return adapter.data / "tasks" / task_id / "http" / "gate.json"


def authorize(adapter, store, task_id, body):
    """Verify and atomically consume the erase token. Returns ``(status, payload)``.

    403: unknown task/token, bad signature, or any mismatch (token stays unconsumed);
    409: token already used or expired; 200: ``{"authorized": true}``.  Nothing secret is
    returned or logged; the caller must not log the body.
    """

    def deny(code, status=403):
        return status, {"authorized": False, "reason_code": code}

    event, signature = body.get("event"), body.get("signature")
    if set(body) != {"event", "signature"} or not isinstance(event, dict) or not isinstance(
        signature, str
    ):
        return deny("BAD_REQUEST")
    if set(event) != ERASE_BODY_KEYS or event.get("task_id") != task_id:
        return deny("BAD_EVENT")
    task = store.get(task_id)
    if not task or install_mode.task_mode(task) != "http" or task.get("status") != "running":
        return deny("TASK_NOT_AUTHORIZABLE")
    http = task.get("http") or {}
    if http.get("state") not in PRE_INSTALL + ("INSTALLING",) or not http.get("claim"):
        return deny("TASK_STATE")
    try:
        binding = json.loads(
            (adapter.data / "tasks" / task_id / "event-binding.json").read_text()
        )
        expected = hmac.new(
            bytes.fromhex(event_key(adapter, binding)), canonical(event), hashlib.sha256
        ).hexdigest()
    except (OSError, ValueError, KeyError):
        return deny("NO_BINDING")
    if not hmac.compare_digest(expected, signature):
        return deny("BAD_SIGNATURE")
    nonce = event.get("nonce")
    if (
        not re.fullmatch(r"[0-9a-f-]{36}", str(event.get("boot_id", "")))
        or not isinstance(nonce, str)
        or not re.fullmatch(r"[0-9a-f]{32}", nonce)
    ):
        return deny("BAD_EVENT")
    refusal = None
    if str(event["attempt"]) != str(binding["attempt"]):
        refusal = "ATTEMPT_MISMATCH"
    elif event["disk_serial"] != binding.get("disk_serial") or not binding.get("disk_serial"):
        refusal = "DISK_MISMATCH"
    elif not (
        event["seed_sha256"] == task.get("user_data_sha256") == binding.get("user_data_sha256")
    ):
        refusal = "SEED_MISMATCH"
    token_hash = hashlib.sha256(nonce.encode()).hexdigest()
    with store.db() as db:
        row = db.execute("SELECT * FROM boot_tokens WHERE token_hash=?", (token_hash,)).fetchone()
    if row is None or row["task_id"] != task_id:
        return deny("NO_TOKEN")
    if json.loads(row["data"] or "{}").get("purpose") != "erase":
        return deny("NO_TOKEN")
    if row["used"] is not None or row["expires"] <= time.time():
        return deny("TOKEN_USED_OR_EXPIRED", 409)
    if refusal:
        # The request is authentic but wrong: burn this attempt for the executor to report.
        atomic_json(
            gate_path(adapter, task_id),
            {"state": "refused", "reason": refusal, "at": time.time()},
        )
        return deny(refusal)
    consumed = store.boot_token_consume(token_hash)
    if consumed is None or consumed["task_id"] != task_id:
        return deny("TOKEN_USED_OR_EXPIRED", 409)
    atomic_json(
        gate_path(adapter, task_id),
        {
            "state": "authorized",
            "authorized_at": time.time(),
            "disk_serial": event["disk_serial"],
            "seed_sha256": event["seed_sha256"],
            "boot_id": event["boot_id"],
            "token_id": token_hash[:12],
        },
    )
    return 200, {"authorized": True, "expires_in": 60}


# ---- helpers ---------------------------------------------------------------------------------
class NullConsole:
    """Used when no SOL session can be attached; polling is a no-op."""

    text = ""

    def attach(self):
        pass

    def detach(self):
        pass

    def poll(self):
        time.sleep(1)


def _mac_dash(mac):
    return "-".join(mac.lower().split(":"))


class HttpInstaller:
    def __init__(self, executor, task):
        self.ex, self.task = executor, task
        self.adapter, self.store = executor.adapter, executor.store
        self.http = task.setdefault("http", {})
        self.folder = self.adapter.data / "tasks" / task["id"]
        self.hdir = self.folder / "http"
        self.profile = None
        self.facts = {}

    # -- plumbing ---------------------------------------------------------------------------
    def save(self):
        self.task["updated_at"] = time.time()
        self.store.save(self.task)

    def reached(self, state):
        current = self.http.get("state")
        if current == "CLOSING":  # closing keeps the sub-state it interrupted
            current = (self.http.get("close_wait") or {}).get("from_state")
        return current in ORDER and ORDER.index(current) >= ORDER.index(state)

    def state(self, state, message=None):
        self.http["state"] = state
        if message:
            self.ex.event(self.task, STAGE.get(state, self.task.get("stage", "preflight")), message)
        else:
            self.save()

    def secrets(self):
        path = self.hdir / "secrets.json"
        return json.loads(path.read_text()) if path.is_file() else {}

    def attempt(self):
        return str((self.task.get("retry_attempt") or {}).get("number", 0))

    def cfg(self):
        return self.adapter.config.get("http_install") or {}

    def timers(self):
        return profiles.timers(self.profile or profiles.PROFILES["generic"], self.adapter.config)

    @staticmethod
    def _h(value):
        return sha(json.dumps(value or None, sort_keys=True, default=str))

    def _pending_put(self, key, action, purpose, kind, expect, before):
        entry = {"action": action, "purpose": purpose, "kind": kind, "at": time.time()}
        if expect:
            entry["suffix"] = expect["suffix"]
            entry["expect"] = {k: self._h(v) for k, v in expect["values"].items()}
            if before is not None:
                entry["before"] = {k: self._h(before.get(k)) for k in expect["values"]}
            entry["params_hash"] = self._h(entry["expect"])
        self.http.setdefault("pending_writes", {})[key] = entry
        self.save()  # recorded before the gateway/BMC is touched

    def _pending_pop(self, key):
        self.http.get("pending_writes", {}).pop(key, None)
        self.save()

    def resolver(self, device):
        """``resolve(row)`` for the gateway: read the BMC and decide whether an earlier unknown
        write of the same action/purpose took effect (True), did not (False) or can't be told
        (None, which keeps the row blocking)."""

        def resolve(row):
            for entry in self.http.get("pending_writes", {}).values():
                if entry.get("action") != row.get("action_type") or entry.get("purpose") != row.get("purpose"):
                    continue
                if "expect" not in entry:
                    return None
                data = boot_control.read(self.adapter, device, entry["suffix"])["data"]
                actual = data.get("Attributes") if entry["suffix"].startswith("/Bios") else data.get("Boot")
                actual = {k: self._h((actual or {}).get(k)) for k in entry["expect"]}
                if actual == entry["expect"]:
                    return True
                if entry.get("before") and actual == entry["before"]:
                    return False
            return None

        return resolve

    def _clear_http_uri(self, device, boot):
        """Clear HttpBootUri: PATCH null first; on a 400 rejection (NotSent) PATCH "" once."""
        cleared = lambda: (
            boot_control.read(self.adapter, device)["data"].get("Boot", {}).get("HttpBootUri") in (None, "")
        )
        rejected = []

        def send_null():
            try:
                return boot_control.patch(self.adapter, device, "", {"Boot": {"HttpBootUri": None}})
            except NotSent as error:
                if getattr(error, "status", None) == 400:
                    rejected.append(True)
                raise

        try:
            self.act(
                "HTTP_BOOT_OVERRIDE_CLEAR", "restore_uri_null", send_null,
                readback=lambda _: cleared(),
                device=device, kind="boot", expect={"suffix": "", "values": {"HttpBootUri": None}},
                before=boot,
            )
            self.ex.event(self.task, "restore", "HttpBootUri 原值为空，已用 PATCH null 清空。")
            return
        except HttpAttention:
            if not rejected:
                raise
        self.act(
            "HTTP_BOOT_OVERRIDE_CLEAR", "restore_uri_empty",
            lambda: boot_control.patch(self.adapter, device, "", {"Boot": {"HttpBootUri": ""}}),
            readback=lambda _: cleared(),
            device=device, kind="boot", expect={"suffix": "", "values": {"HttpBootUri": ""}},
            before=boot,
        )
        self.ex.event(self.task, "restore", "BMC 拒绝 null（400），已改用 PATCH 空字符串清空 HttpBootUri。")

    def act(self, action, purpose, send, *, readback=None, device=None, kind=None, expect=None, before=None):
        """The only write path. Self-issued task grant: needs the operator's explicit task
        confirmation, otherwise ``BLOCKED`` before the ledger is touched.

        The potential write is persisted in ``http["pending_writes"]`` first and only dropped
        on a confirmed result or a provable non-send; ``unknown`` stays so that cleanup/restore
        know a write may have landed. ``kind``: boot | bios | power | local."""
        if not self.task.get("impact_authorization"):
            raise HttpBlocked("任务缺少操作员对写入动作的明确确认，不执行任何 BMC 写入。")
        gateway = getattr(self.adapter, "gateway", None)
        counter = self.store.ledger_count(self.task["id"], action, purpose) + 1
        key = uuid.uuid4().hex[:12]
        self._pending_put(key, action, purpose, kind or "local", expect, before)
        if gateway is None:
            result = send()
            self._pending_pop(key)
            return result
        idem = "%s:%s:%s:%s:%s" % (self.task["id"], self.attempt(), action, purpose, counter)
        params = {
            "serial": self.task["device"],
            "purpose": purpose,
            "attempt": self.attempt(),
            "origin": "task",
            "idempotency_key": idem,
        }
        grant = gateway.issue_grant(action, task_id=self.task["id"], kind="task", ttl=900)
        try:
            result = gateway.execute(
                self.task["id"], action, params, send, grant=grant, readback=readback,
                resolve=self.resolver(device) if device is not None else None,
            )
        except BaseException as error:
            row = next(
                (r for r in self.store.ledger_list(task_id=self.task["id"], limit=10)
                 if r.get("idempotency_key") == idem),
                None,
            )
            if isinstance(error, (NotSent, ActionDenied)) or (row and row["state"] in ("failed_not_sent", "denied")):
                self._pending_pop(key)  # provably not sent
            elif row:
                self.http["pending_writes"][key]["ledger_id"] = row["id"]
                self.save()
            if isinstance(error, NotSent):
                # Recorded as failed_not_sent; never retried here (a retry needs operator review).
                raise HttpAttention("写入未发出（%s）；不自动重试。" % str(error)[:120]) from None
            if isinstance(error, (ActionDenied, ActionUnknown)):
                raise HttpAttention("动作网关未放行或结果未知：%s（不重放）" % error) from None
            raise
        self._pending_pop(key)
        self.http.setdefault("ledger_ids", []).append(result.ledger_id)
        return result.value

    def device(self):
        ex, task = self.ex, self.task
        if task.get("execution_device"):
            device = ex.task_device(task)
        else:
            device = local_inventory.device(self.adapter, task["device"])
            if device is None:
                device = ex.task_device(task)
            plan = task.get("installation_plan") or {}
            device.update(
                {k: plan[k] for k in ("management_ip", "prefixlen", "gateway", "boot_mac") if k in plan}
            )
        if not device.get("redfish_system"):
            raise HttpBlocked("本地设备记录缺少 Redfish System 路径，请在设备登记页重新登记。")
        if device.get("credential_source") != "file":
            # HTTP mode reads the BMC credential only from the local inventory's 0600 file.
            raise HttpBlocked("HTTP 装机只使用设备登记时保存的本地凭据文件；请在设备登记页重新登记。")
        device.setdefault(
            "instance_id", task.get("instance_id") or str(uuid.uuid5(uuid.NAMESPACE_URL, task["id"]))
        )
        if not device.get("disk_serial"):
            raise HttpBlocked("设备规划没有系统盘序列号，擦盘门闩无法绑定目标盘。")
        return device

    def read(self, device, path):
        return self.adapter.redfish_read(device["bmc_ip"], path, self.adapter.credentials(device))

    # -- preflight --------------------------------------------------------------------------
    def preflight(self, device):
        """Read-only. Compares the plan with what the BMC reports; any mismatch blocks."""
        if not self.http.get("state") or self.http["state"] == "BLOCKED":
            self.state("PREFLIGHT", "HTTP 装机：只读核对 BMC、BIOS、启动项并与设备规划比对。")
        read = lambda path: self.read(device, path)
        checks = []

        def check(name, passed, detail=""):
            checks.append({"name": name, "passed": bool(passed), "detail": detail})
            return passed

        base = device["redfish_system"]
        system = read(base)
        self.profile = profiles.profile_for(system, self.cfg().get("profile"))
        boot = system.get("Boot", {})
        check("BMC 主机序列号与规划一致", system.get("SerialNumber") == device["serial"])
        if device.get("model"):
            check("机型与规划一致", device["model"].lower() in str(system.get("Model", "")).lower())
        check("电源状态可识别", system.get("PowerState") in ("On", "Off"), str(system.get("PowerState")))
        check("BMC 支持 UEFI HTTP 单次启动", profiles.allowable_ok(self.profile, boot))
        try:
            self.base_url()
            check("HTTP 引导服务地址已配置", True)
        except HttpBlocked as error:
            check("HTTP 引导服务地址已配置", False, str(error))
        check(
            "HTTP BootService 监听已启用",
            getattr(self.adapter, "boot_service", None) is not None,
            "需运维通过部署配置启用 bootService；本流程不会启动它。",
        )
        if not self.reached("OVERRIDE_SET"):
            check(
                "无他人启动覆盖",
                boot.get("BootSourceOverrideEnabled") in (None, "Disabled"),
                str(boot.get("BootSourceOverrideEnabled")),
            )
        # BMC MAC
        try:
            macs = set()
            for member in read("/redfish/v1/Managers").get("Members", [])[:4]:
                manager = read(member["@odata.id"])
                link = (manager.get("EthernetInterfaces") or {}).get("@odata.id")
                if link:
                    for nic in read(link).get("Members", [])[:8]:
                        mac = read(nic["@odata.id"]).get("MACAddress")
                        if mac:
                            macs.add(mac.lower())
            check("BMC MAC 与规划一致", device["bmc_mac"].lower() in macs)
        except (RuntimeError, ValueError, KeyError, TypeError):
            check("BMC MAC 与规划一致", False, "BMC MAC 无法读取，无法核对")
        # BIOS, boot options, Secure Boot and disks: an unreadable safety fact is "unknown" and
        # blocks; it is never treated as a pass.
        spec = self.profile.get("bios_http")
        bios, bios_pending, bios_note = {}, {}, None
        try:
            bios = read(base + "/Bios").get("Attributes", {})
        except (RuntimeError, ValueError, OSError, KeyError, TypeError, AttributeError):
            bios_note = "BIOS 属性读取失败"
        if spec:
            # The BIOS switch decides whether a BIOS write + activation reboot happens.
            check("BIOS HTTP 开关当前值可读取", bios_note is None, bios_note or "")
            try:
                bios_pending = read(base + spec["path"]).get("Attributes", {})
                check("BIOS 待生效配置可读取", True)
            except (RuntimeError, ValueError, OSError, KeyError, TypeError, AttributeError):
                check("BIOS 待生效配置可读取", False, "无法读取 %s，不能确认是否有他人待生效的 BIOS 改动" % spec["path"])
        assessment = http_assess.existing_system(read, base)
        facts = assessment["facts"]
        if device.get("boot_mac"):
            if facts["lom_mac"]:
                check("启动网口 MAC 与规划一致", facts["lom_mac"] == device["boot_mac"].lower())
            else:
                # Not a data-safety fact (a wrong NIC only fails to boot); say so instead of skipping silently.
                check("启动网口 MAC 与规划一致", True, "BMC 启动项未报告启动网口 MAC，未能核对")
        allow = bool(self.task.get("allow_reinstall"))
        if not self.reached("ARMED"):
            passed, detail = http_assess.reinstall_verdict(assessment, allow)
            check("目标机无既有系统，或已确认重装", passed, detail)
            basis = {
                "state": assessment["state"],
                "allow_reinstall": allow,
                "confirmed_serial": (self.task.get("reinstall_confirmation") or {}).get("serial"),
                "detail": detail,
            }
            if basis != {k: (self.http.get("reinstall") or {}).get(k) for k in basis}:
                self.http["reinstall"] = dict(basis, at=time.time())
                self.ex.event(
                    self.task, "preflight",
                    "重装判定：%s；%s" % (
                        http_assess.STATE_LABEL[assessment["state"]],
                        ("操作员已确认允许重装并核对序列号，依据：" + detail) if allow else detail,
                    ),
                )
        # Secure Boot: only decisive while the profile has not validated it on this model.
        secure_note = None
        try:
            secure = read(base + "/SecureBoot")
            enabled = secure.get("SecureBootEnable")
            if not isinstance(enabled, bool):
                secure_note = "BMC 未报告 SecureBootEnable"
            elif enabled and not self.profile["secure_boot_validated"]:
                check("Secure Boot 已在该机型验证", False, "Secure Boot 开启且该机型未验证")
        except (RuntimeError, ValueError, OSError, KeyError, TypeError, AttributeError):
            secure_note = "无法读取 /SecureBoot"
        if secure_note and not self.profile["secure_boot_validated"]:
            check("Secure Boot 状态可确认", False, secure_note + "；该机型未验证 Secure Boot，无法确认其已关闭")
        # Disks: the gate re-checks inside the OS, but the BMC view must agree first.
        disks_note = "已读取"
        for name, passed, detail in http_assess.disk_checks(read, system, device):
            check(name, passed, detail)
            if detail.startswith("无法读取 BMC 磁盘清单"):
                disks_note = "未读取"
        self.facts = dict(
            facts,
            bios=bios,
            bios_pending=bios_pending,
            power=system.get("PowerState"),
            http_bios_active=profiles.bios_active(self.profile, bios, facts["http_option"]),
        )
        if "snapshot" not in self.http:
            snapshot = {
                "profile": self.profile["id"],
                "model": system.get("Model"),
                "serial": system.get("SerialNumber"),
                "power": system.get("PowerState"),
                "boot": {
                    k: boot.get(k)
                    for k in (
                        "BootSourceOverrideTarget", "BootSourceOverrideEnabled",
                        "BootSourceOverrideMode", "HttpBootUri",
                    )
                },
                "bios": {spec["attr"]: bios.get(spec["attr"])} if spec else {},
                "bios_pending": {spec["attr"]: bios_pending.get(spec["attr"])} if spec else {},
                "lom_mac": facts["lom_mac"],
                "http_option": facts["http_option"],
                "disk_os": facts["disk_os"],
                "reinstall_state": assessment["state"],
                "disks": disks_note,
            }
            self.http.update(snapshot=snapshot, snapshot_sha256=digest(snapshot))
        self.http.update(profile=self.profile["id"], preflight={"checks": checks, "at": time.time()})
        failed = [c for c in checks if not c["passed"]]
        if failed:
            self.http["state"] = "BLOCKED"
            raise HttpBlocked("HTTP 装机预检未通过：" + "；".join(
                c["name"] + (("（" + c["detail"] + "）") if c["detail"] else "") for c in failed
            ))
        if not self.reached("READY"):
            self.state("READY", "HTTP 装机预检通过：设备、BMC 能力与规划一致，尚未写入任何内容。")

    # -- materials / seed / arm -------------------------------------------------------------
    def boot_service(self):
        """B's BootService. Prefer a shared instance (``adapter.boot_service``) so the claim
        lock is common with the listener; otherwise build a private one over the same store."""
        service = getattr(self.adapter, "boot_service", None)
        if service is None:
            from types import SimpleNamespace

            from pxeye.services.boot_service import BootService
            from pxeye.services.os_library import OSLibrary

            app = SimpleNamespace(
                store=self.store,
                adapter=self.adapter,
                os_library=OSLibrary(self.adapter, store=self.store),
            )
            service = BootService(app, self.adapter.config.get("boot_service") or {})
        return service

    def base_url(self):
        from pxeye.services import http_boot_config

        value = http_boot_config.public_base_url(self.adapter)[0] or self.cfg().get("boot_base_url")
        if not value:
            raise HttpBlocked("未配置 HTTP 引导服务的公开地址（boot_service.public_base_url）。")
        return str(value).rstrip("/")

    def os_row(self, device):
        from pxeye.services.os_library import OSLibrary

        if not device.get("os_id"):
            raise HttpBlocked("设备规划未选择 OS 版本。")
        library = OSLibrary(self.adapter, store=self.store)
        row = library.read(device["os_id"])
        if row.get("status") not in ("prepared", "registered"):
            raise HttpBlocked("OS 材料尚未准备完成。")
        return library, row

    def materials(self, device):
        """Local files of the OS row: size + SHA256 (cached by inode/size/mtime), no URL reads."""
        from pxeye.services.os_library import HTTP_MATERIAL_FILES

        library, row = self.os_row(device)
        files = {"iso": "install.iso", "kernel": "kernel", "initrd": "initrd",
                 "shim": HTTP_MATERIAL_FILES["shim"], "grub": HTTP_MATERIAL_FILES["grub"]}
        entries = {m.get("name"): m for m in row.get("materials", [])}
        missing = [n for n in files if n not in entries]
        if missing:
            raise HttpBlocked("OS 材料缺少 HTTP 引导所需文件：" + ",".join(missing))
        self.ex.event(self.task, "materials", "核对本地安装材料的大小与 SHA256。")
        cache_path = self.adapter.data / "observations" / "material-sha.json"
        try:
            cache = json.loads(cache_path.read_text())
        except (OSError, ValueError):
            cache = {}
        reports = []
        for name, filename in files.items():
            path = library.root / row["id"] / filename
            try:
                st = path.stat()
            except OSError:
                raise HttpBlocked("材料文件不存在：" + name) from None
            key = "%s:%s:%s:%s" % (path, st.st_ino, st.st_size, int(st.st_mtime))
            if st.st_size != entries[name]["size"]:
                raise HttpBlocked("材料大小不匹配：" + name)
            if key not in cache:
                h = hashlib.sha256()
                with path.open("rb") as f:
                    for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
                        h.update(block)
                cache[key] = h.hexdigest()
            if cache[key] != entries[name]["sha256"]:
                raise HttpBlocked("材料摘要不匹配：" + name)
            reports.append({"name": name, "size": st.st_size, "sha256": cache[key]})
        atomic_json(cache_path, cache)
        self.task["material_verification"] = reports
        self.http["os"] = {"id": row["id"], "architecture": row.get("architecture")}
        try:
            library.ensure_capabilities(row["id"])  # background; an unknown result renders url=
        except Exception:
            pass
        self.ex.event(self.task, "materials", "ISO、kernel、initrd、shim、grub 摘要均匹配。")
        seed = entries.get("nocloud_user_data")
        if seed:
            path = library.root / row["id"] / HTTP_MATERIAL_FILES["nocloud_user_data"]
            if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == seed["sha256"]:
                return path.read_text()
        return None

    def configure(self, device, iso_text):
        task = self.task
        if self.http.get("claim"):
            self.revoke()  # a re-run after BLOCKED never leaves an older claim servable
            self.http.pop("claim")
        self.base_url()
        events_url = urlsplit(self.adapter.config.get("installer_events_url", ""))
        if not events_url.hostname:
            raise HttpBlocked("缺少安装事件回传地址，门闩无法授权。")
        self.hdir.mkdir(parents=True, mode=0o700, exist_ok=True)
        nonce = secrets.token_hex(16)  # erase token; only its hash is stored in the DB
        secret_file = self.hdir / "secrets.json"
        atomic_json(secret_file, {"nonce": nonce})
        secret_file.chmod(0o600)
        self.http["gate_cfg"] = {
            "url": "%s://%s/api/tasks/%s/authorize" % (events_url.scheme, events_url.netloc, task["id"]),
            "nonce": nonce,
        }
        try:
            config = self.adapter.render(device, task)
        finally:
            self.http.pop("gate_cfg", None)
        text, overlay = config["user_data"], None
        if iso_text:
            text, overlay = merge_seed(iso_text, text)
            binding = json.loads((self.folder / "event-binding.json").read_text())
            binding.pop("user_data_sha256", None)
            freeze(self.adapter, binding, text)
        config["user_data"] = text
        self.http["seed_overlay"] = overlay or {"iso_seed": False}
        digest_value = sha(text)
        task["user_data_sha256"] = digest_value
        # Contract with BootService: bytes under http-seed/, hash in task["http_install"].
        task["http_install"] = {"user_data_sha256": digest_value}
        (self.folder / "rendered-os.json").write_text(json.dumps(config))
        seed = self.folder / "http-seed"
        seed.mkdir(mode=0o700, exist_ok=True)
        (seed / "user-data").write_text(text)
        (seed / "meta-data").write_text("instance-id: %s-%s\n" % (task["id"], self.attempt()))
        (seed / "vendor-data").write_text("")
        for path in seed.iterdir():
            path.chmod(0o600)
        self.ex.event(task, "configure", "已生成 HTTP 装机 seed 与擦盘门闩配置。", sha256=digest_value)

    def claim_id(self):
        return self.secrets().get("claim_id")

    def boot_uri(self, device):
        claim = self.store.boot_claim_get(self.claim_id())
        if not claim:
            raise HttpAttention("引导凭据不存在，无法生成引导地址。")
        arch = claim["arch"]
        shim = "bootaa64.efi" if arch == "aarch64" else "bootx64.efi"
        return self.base_url() + self.boot_service().claim_path(claim, shim)

    def claim_ttl(self):
        from pxeye.services import http_boot_config

        return http_boot_config.claim_ttl_override(self.adapter) or profiles.claim_ttl(
            self.profile, self.adapter.config
        )

    def arm(self, device):
        task = self.task
        arch = {"arm64": "aarch64", "aarch64": "aarch64", "amd64": "x86_64", "x86_64": "x86_64"}.get(
            str(self.http["os"]["architecture"]).lower()
        )
        if not arch:
            raise HttpBlocked("OS 架构不受 HTTP 引导支持。")
        from pxeye.services import http_boot_config

        if arch not in http_boot_config.enabled_arches(self.adapter):
            raise HttpBlocked("HTTP 引导配置未允许该架构：" + arch)
        ttl = self.claim_ttl()
        task["observation_deadline"] = time.time() + ttl
        attempt = self.attempt()

        def send():
            claim = self.boot_service().issue_claim(
                task, self.http["os"]["id"], arch, ttl=ttl, console=self.console_name(device)
            )
            tokens = self.secrets() | {"claim_id": claim["id"]}
            atomic_json(self.hdir / "secrets.json", tokens)
            (self.hdir / "secrets.json").chmod(0o600)
            self.store.boot_token_put(
                sha(tokens["nonce"]), claim["id"], task["id"], claim["expires"],
                {"purpose": "erase", "attempt": attempt},
            )
            return claim

        claim = self.act("HTTP_INSTALL_ARM", "arm", send)
        self.http["claim"] = {"ref": sha(claim["id"])[:12], "armed_at": time.time()}
        self.state("ARMED", "安装材料、seed 与一次性凭据已就绪（ARMED）；尚未写入 BMC。")

    def console_name(self, device):
        value = self.adapter.config.get("serial_consoles", {}).get(device["serial"], "")
        return value if re.fullmatch(r"(?:ttyS|ttyAMA|hvc|ttyTHS)\d+", value or "") else None

    # -- boot -------------------------------------------------------------------------------
    def power(self, device, purpose):
        """``On`` when the host is off, else ``ForceRestart``; at most two restarts per task,
        plus one separate ``iso_param_fallback`` restart.
        PowerCycle/ForceOff are never issued (and are permanently denied by the gateway)."""
        system = boot_control.read(self.adapter, device)["data"]
        kind = "On" if system.get("PowerState") == "Off" else "ForceRestart"
        fallback = "pwr:" + FALLBACK_PURPOSE
        rows = [(p["type"], p.get("purpose")) for p in self.http.get("power", [])] + [
            ("ForceRestart", e.get("purpose"))
            for e in self.http.get("pending_writes", {}).values()
            if e["kind"] == "power"
        ]
        if kind == "ForceRestart":
            if purpose == fallback:
                if any(t == "ForceRestart" and p == fallback for t, p in rows):
                    raise HttpAttention("ISO 参数回退重启额度（1 次）已用尽；不自动 PowerCycle。")
            elif sum(1 for t, p in rows if t == "ForceRestart" and p != fallback) >= 2:
                raise HttpAttention("电源重启预算（2 次）已用尽；不自动 PowerCycle。")
        result = self.act(
            "BMC_POWER_RESET", purpose, lambda: boot_control.reset(self.adapter, device, kind),
            kind="power",
        )
        self.http.setdefault("power", []).append(
            {"type": kind, "accepted_at": time.time(), "purpose": purpose}
        )
        self.http["reset_at"] = time.time()
        return result

    def bios_phase(self, device):
        spec = self.profile["bios_http"]
        body = profiles.bios_body(self.profile)
        profiles.check_body(self.profile, body)
        self.state("BIOS_PREP", "HTTP 启动开关未生效：写入 BIOS 开关并读回，随后受控重启一次使其生效。")
        path = spec["path"]

        def readback(_):
            return (
                boot_control.read(self.adapter, device, path)["data"]
                .get("Attributes", {})
                .get(spec["attr"])
                == spec["on"]
            )

        self.act(
            "HTTP_BIOS_WRITE", "bios",
            lambda: boot_control.patch(self.adapter, device, path, body), readback=readback,
            device=device, kind="bios",
            expect={"suffix": path, "values": body["Attributes"]}, before=self.facts.get("bios_pending"),
        )
        self.http["bios"] = {"written": True, "attr": spec["attr"], "value": spec["on"], "at": time.time(), "rewrites": 0}
        self.power(device, "pwr:activate")
        self.state("WAIT_BIOS_EFFECTIVE", "已发送激活重启，等待 BIOS HTTP 开关实际生效（回读确认后才写启动覆盖）。")
        deadline = time.monotonic() + self.timers()["bios"]
        while time.monotonic() < deadline:
            self.ex.check_close_requested(self.task)
            time.sleep(15)
            try:
                system = boot_control.read(self.adapter, device)["data"]
                if system.get("BootProgress", {}).get("LastState") == "SetupEntered":
                    raise HttpAttention("主机停在 BIOS Setup，不再重启；请人工核对。")
                bios = self.read(device, device["redfish_system"] + "/Bios").get("Attributes", {})
                options = [
                    self.read(device, m["@odata.id"])
                    for m in self.read(device, device["redfish_system"] + "/BootOptions").get("Members", [])[:64]
                ]
            except HttpAttention:
                raise
            except (RuntimeError, ValueError, KeyError):
                continue  # BMC busy while POSTing: observation only
            facts = profiles.boot_option_facts(options)
            if bios.get(spec["attr"]) == spec["on"] or facts["http_option"]:
                self.http["bios"]["effective_at"] = time.time()
                return
            if bios.get(spec["attr"]) is not None and bios.get(spec["attr"]) != spec["on"]:
                # Written value reverted by the BMC/Setup: rewrite exactly once, then stop.
                if self.http["bios"]["rewrites"] >= 1:
                    raise HttpAttention("BIOS HTTP 开关被回写为关闭；已重写过一次，需人工核对。")
                self.http["bios"]["rewrites"] += 1
                self.act(
                    "HTTP_BIOS_WRITE", "bios:rewrite",
                    lambda: boot_control.patch(self.adapter, device, path, body), readback=readback,
                    device=device, kind="bios", expect={"suffix": path, "values": body["Attributes"]},
                )
        raise HttpAttention("等待 BIOS HTTP 开关生效超时；不自动重复重启。")

    def override_phase(self, device, purpose):
        n = len(self.http.get("boots", [])) + 1
        system = boot_control.read(self.adapter, device)["data"]
        uri = self.boot_uri(device)
        plan = boot_control.http_once_plan(self.profile, system, uri)
        self.state("OVERRIDE_SET", "写入 HttpBootUri 与 UefiHttp/Once 并读回；读回一致后才发送重启。")
        self.act(
            "HTTP_BOOT_URI_SET", "ovr:%d" % n,
            lambda: boot_control.patch(self.adapter, device, "", plan["body"]),
            readback=lambda _: boot_control.readback_boot(self.adapter, device, plan["body"]),
            device=device, kind="boot",
            expect={"suffix": "", "values": plan["body"]["Boot"]}, before=system.get("Boot"),
        )
        self.http.setdefault("boots", []).append(
            {"uri": http_receipt.redact_uri(uri), "readback": True, "at": time.time(), "purpose": purpose}
        )
        self.save()
        self.power(device, "pwr:" + purpose)
        self.state("REBOOT_SENT", "已发送重启，等待主机请求引导文件。")

    def boot(self, device):
        if not self.facts.get("http_bios_active", True) and not self.http.get("bios"):
            self.bios_phase(device)
        elif self.http.get("bios") and not self.http["bios"].get("effective_at"):
            raise HttpAttention("BIOS 开关尚未确认生效；需人工核对后新建任务。")
        self.override_phase(device, "first")

    # -- observe boot ------------------------------------------------------------------------
    def claim_view(self):
        """Claim record plus first event time per kind (BootService events: ``ts``/``kind``).

        Only events after the last ``claim_rearmed`` count (the iso-param fallback boot starts a
        new epoch), so shim/kernel/initrd/ISO timing and the gate budget restart with it."""
        claim = self.store.boot_claim_get(self.claim_id()) or {}
        kinds = {}
        events = claim.get("events", []) or []
        epoch = max((i for i, e in enumerate(events) if e.get("kind") == "claim_rearmed"), default=-1)
        for event in events[epoch + 1 :]:
            kind = event.get("kind")
            if kind == "grubcfg_dispatched" and event.get("detail") != "armed":
                kind = "grubcfg_hold"
            kinds.setdefault(kind, event)
        return claim, kinds

    def gate_state(self):
        path = gate_path(self.adapter, self.task["id"])
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def iso_param_fallback(self, device, claim, window):
        """Kernel/initrd were served with ``iso-url=`` but no ISO request followed: mark the OS,
        re-arm the claim and restart once more with ``url=``.  Runs before the erase gate (the
        disk is untouched).  Own budget of one restart; every write goes through ``act``; an
        interrupted attempt is never replayed (``iso_fallback.state == "started"``)."""
        task = self.task
        if self.gate_state().get("state") in ("authorized", "refused") or "iso_get" in self.claim_view()[1]:
            return  # the installer moved on in the meantime: nothing to repair
        param = claim.get("iso_param")
        reason = (
            "kernel/initrd 已取走，%d 秒内未收到 ISO 请求；casper 未采用 %s=，改用 %s= 再引导一次。"
            % (window, param, ISO_PARAM_DEFAULT)
        )
        self.http["iso_fallback"] = {
            "state": "started", "at": time.time(), "param": param, "to": ISO_PARAM_DEFAULT,
            "window": window, "reason": reason,
        }
        self.save()
        self.ex.event(task, "pxe", "触发 ISO 参数回退：" + reason)
        from pxeye.services.os_library import OSLibrary

        OSLibrary(self.adapter, store=self.store).mark_iso_url_unavailable(
            self.http["os"]["id"],
            "%s 未被采用：任务 %s 在 kernel/initrd 取走后 %d 秒内无 ISO 请求" % (param, task["id"], window),
            task["id"],
        )
        ttl = self.claim_ttl()
        self.act(
            "HTTP_INSTALL_ARM", "arm:" + FALLBACK_PURPOSE,
            lambda: self.boot_service().rearm_claim(self.claim_id(), ttl, FALLBACK_PURPOSE),
        )
        task["observation_deadline"] = time.time() + ttl
        self.override_phase(device, FALLBACK_PURPOSE)
        self.http["iso_fallback"].update(state="restarted", done=True, restarted_at=time.time())
        self.state("WAIT_SHIM", "ISO 参数回退：已重设 HTTP 启动覆盖并受控重启，本次改用 %s=；等待主机重新取得 shim。" % ISO_PARAM_DEFAULT)

    def wait_boot(self, device, console):
        timers = self.timers()
        if not self.reached("WAIT_SHIM"):
            self.state("WAIT_SHIM", "等待主机从 PXEye 取得 shim。")
        missed = bool(self.http.get("first_boot_miss"))
        if (self.http.get("iso_fallback") or {}).get("state") == "started":
            raise HttpAttention("ISO 参数回退执行中被中断，结果未知；不重放，需人工核对。")
        while True:
            self.ex.check_close_requested(self.task)
            console.poll()
            now0 = time.time()
            gate = self.gate_state()
            if gate.get("state") == "refused":
                self.http["state"] = "GATE_REFUSED"
                raise HttpAttention("擦盘门闩拒绝授权（%s）；未擦盘，本轮已作废。" % gate.get("reason"))
            if gate.get("state") == "authorized":
                self.http["gate"] = gate | {"state": "authorized"}
                return
            claim, kinds = self.claim_view()
            self.http["claim"].update(bound_ip=claim.get("client_ip"), bound_at=claim.get("bound_at"))
            self.http["events_summary"] = {k: (v or {}).get("ts") for k, v in kinds.items()}
            fallback = self.http.get("iso_fallback") or {}
            epoch = 1 if fallback.get("done") else 0
            if "iso_param" in kinds and self.http.get("iso_param_epoch") != epoch:
                name, why = claim.get("iso_param"), claim.get("iso_param_reason")
                self.http.update(iso_param={"name": name, "reason": why, "after_fallback": bool(epoch)}, iso_param_epoch=epoch)
                self.ex.event(
                    self.task, "pxe",
                    "grub.cfg 已下发：ISO 地址使用 %s=（%s）。" % (name, ISO_PARAM_REASONS.get(why, why)),
                )
            if "claim_bind_rejected" in kinds:
                raise HttpAttention("BootService 拒绝了来源地址绑定（地址歧义或错绑）；不猜测，需人工核对。")
            if claim.get("state") in ("revoked",) or claim.get("expires", now0) <= time.time():
                raise HttpAttention("引导凭据已失效或过期；本轮作废。")
            now = time.time()
            reset_at = self.http.get("reset_at", now)
            if "shim_get" in kinds and self.http["state"] == "WAIT_SHIM":
                self.state("WAIT_KERNEL", "已取得 shim，等待 grub.cfg、kernel、initrd 与擦盘门闩。")
            if "shim_get" not in kinds and now - reset_at > timers["shim"]:
                if fallback.get("done"):
                    raise HttpAttention("ISO 参数回退重启后仍未收到 shim 请求；不自动 PowerCycle，需人工核对。")
                if missed:
                    raise HttpAttention("两次重启后仍未收到 shim 请求；不自动 PowerCycle，需人工核对。")
                # First boot after enabling HTTP may fall back to DHCP; the one-time
                # override is then consumed. One rewrite + one ForceRestart is allowed.
                system = boot_control.read(self.adapter, device)["data"]
                consumed = system.get("Boot", {}).get("BootSourceOverrideEnabled") == "Disabled"
                self.http["first_boot_miss"] = missed = True
                self.http["override_consumed"] = consumed
                self.override_phase(device, "second")
                self.state("WAIT_SHIM", "首次启动未命中 HTTP 引导；已重设一次覆盖并第二次受控重启。")
                continue
            if "kernel_complete" in kinds and "initrd_complete" in kinds and "iso_get" not in kinds:
                served = max(kinds["kernel_complete"]["ts"], kinds["initrd_complete"]["ts"])
                window = timers["iso_fetch"]
                if now - served > window and (claim.get("iso_param") != ISO_PARAM_DEFAULT or fallback.get("done")):
                    if fallback.get("done"):
                        raise HttpAttention(
                            "已回退为 %s= 重启，kernel/initrd 取走后 %d 秒仍无 ISO 请求；未擦盘，需人工核对。回退原因：%s"
                            % (ISO_PARAM_DEFAULT, window, fallback.get("reason"))
                        )
                    self.iso_param_fallback(device, claim, window)
                    continue
            at = lambda k: (kinds.get(k) or {}).get("ts") or now
            if "shim_get" in kinds and "grubcfg_dispatched" not in kinds and now - at("shim_get") > timers["grubcfg"]:
                raise HttpAttention("已取得 shim 但未取得可安装的 grub.cfg（可能为 HOLD）；请核对 IP 绑定与材料。")
            if "grubcfg_dispatched" in kinds and "initrd_complete" not in kinds and now - at("grubcfg_dispatched") > timers["initrd"]:
                raise HttpAttention("已取得 grub.cfg 但未完成 kernel/initrd 下载。")
            if "initrd_complete" in kinds and now - at("initrd_complete") > timers["iso"]:
                raise HttpAttention("kernel/initrd 已取走，但擦盘门闩未在限定时间内授权；不自动重试。")
            self.save()
            time.sleep(5)

    # -- install / verify ---------------------------------------------------------------------
    def set_hdd_once(self, device):
        """After the gate: one attempt, never retried. A failure (including NotSent, e.g. a 412)
        is recorded and surfaces as needs_attention once acceptance has finished; it never
        turns an installed machine into a failed task."""
        body = profiles.hdd_body(self.profile)
        if self.http.get("hdd_once"):
            return
        try:
            self.act(
                "BMC_BOOT_WRITE", "hdd",
                lambda: boot_control.patch(self.adapter, device, "", body),
                readback=lambda _: boot_control.readback_boot(self.adapter, device, body),
                device=device, kind="boot", expect={"suffix": "", "values": body["Boot"]},
            )
            self.http["hdd_once"] = {"at": time.time(), "readback": True}
        except (HttpAttention, HttpBlocked, RuntimeError) as error:
            self.http["hdd_once"] = {"at": time.time(), "error": str(error)[:200]}
        self.save()

    def wait_install(self, device, console, folder, known):
        from pxeye.installation.executor import (
            interactive_installer_failure,
            prewrite_disk_failure, terminal_installer_failure,
        )

        ex, task = self.ex, self.task
        self.state("INSTALLING", "擦盘门闩已通过，安装器开始写盘；此后不自动重试。")
        self.set_hdd_once(device)
        timers = self.timers()
        deadline = time.monotonic() + timers["install"] + timers["ssh"]
        task["observation_deadline"] = time.time() + timers["install"] + timers["ssh"]
        self.save()
        trusted_key, install_finished, last_probe = None, None, 0
        while time.monotonic() < deadline:
            ex.check_close_requested(task)
            console.poll()
            text = console.text
            signed = ex.observe_installation(task, device, known)
            if signed:
                if trusted_key and trusted_key != signed:
                    raise RuntimeError("签名安装事件与已有SSH身份不同。")
                trusted_key = signed
            for kind, detail in (
                ("installer_failed", terminal_installer_failure(text)),
                ("interactive_before_install", interactive_installer_failure(text)),
                ("storage_config_before_write", prewrite_disk_failure(text)),
            ):
                if detail:
                    task["installer_failure"] = {"kind": kind, "detail": detail}
                    raise RuntimeError(detail)
            matches = re.findall(
                r"NICO_UI_HOSTKEY " + re.escape(task["id"]) + r" (ssh-ed25519 [A-Za-z0-9+/=]+)(?: [^\n]*)?\n",
                text,
            )
            if matches and not trusted_key:
                if len(set(matches)) != 1:
                    raise RuntimeError("本轮认证 SOL 返回多个不同的目标 SSH 身份。")
                trusted_key = matches[0]
                known.write_text(device["management_ip"] + " " + trusted_key + "\n")
            if install_finished is None and ex.installation_exited(task, text, trusted_key):
                install_finished = time.monotonic()
                self.state("WAIT_REBOOT", "安装器结束并请求重启；等待启动覆盖被消耗与新系统验收。")
            if time.monotonic() - last_probe < 12:
                continue
            last_probe = time.monotonic()
            if not trusted_key or (not install_finished and not ex.identity_candidate(task, text, trusted_key)):
                continue
            try:
                candidate = ex.accept(device, task, trusted_key, known)
            except Exception:
                candidate = {"passed": False, "error": "等待可信 SSH 首启可达"}
            if candidate["passed"]:
                initial = candidate["report"]
                ex.record_disk_evidence(task, initial, text, trusted_key)
                (folder / "initial.json").write_text(json.dumps(initial, indent=2))
                task["initial"] = initial
                self.state("WAIT_SSH", "基础验收已结束，继续后续检查。")
                return initial, trusted_key
            if task.get("last_acceptance_error") != candidate["error"]:
                task["last_acceptance_error"] = candidate["error"]
                ex.event(task, "firstboot", "首启验收等待：" + candidate["error"])
        raise TimeoutError("HTTP 装机/首启未在限定时间完成；保留现场，不自动重装、不 PowerCycle。")

    # -- restore / revoke -------------------------------------------------------------------
    def revoke(self):
        """Invalidate claim and erase token (idempotent). BootService refuses a revoked claim's
        seed (410) and files; the seed bytes on disk are removed as well."""
        done = {"claim": False, "erase_token": False}
        claim_id = self.claim_id()
        if not claim_id:
            return done
        self.boot_service().revoke_claim(claim_id, "task_end")
        done["claim"] = True
        nonce = self.secrets().get("nonce")
        if nonce:
            self.store.boot_token_consume(sha(nonce))  # already-used is fine
            done["erase_token"] = True
        seed = self.folder / "http-seed"
        if seed.is_dir():
            for path in seed.iterdir():
                path.unlink(missing_ok=True)
        return done

    def written(self):
        """Persisted history (not the current sub-state, which fail/cancel may have replaced)."""
        pending = [e for e in self.http.get("pending_writes", {}).values() if e.get("kind") in ("boot", "bios")]
        return bool(self.http.get("boots") or (self.http.get("bios") or {}).get("written") or pending)

    def restore(self, device, keep_override=False):
        """S10H and cancel/fail cleanup, driven by what was written.

        ``keep_override`` (erase gate already passed): the running installer's Hdd/Once must
        stay, so neither the override nor the claim is touched; only HttpBootUri is restored.
        Only a ``restored`` outcome is final; ``failed`` is retried on the next call (operator
        retry / close_task) and a concurrent call returns the in-progress record.  The BMC
        is read first, so a write whose outcome is unknown is undone from the actual state."""
        prior = self.http.get("restore") or {}
        if prior.get("state") == "restored" and (keep_override or not prior.get("override_kept")):
            return prior
        lock = _RESTORE_LOCKS.setdefault(self.task["id"], threading.Lock())
        if not lock.acquire(blocking=False):
            return dict(prior, state="restoring")
        try:
            return self._restore(device, keep_override, prior)
        finally:
            lock.release()

    def _restore(self, device, keep_override, prior):
        if self.http.get("state") != "RESTORING":
            self.http["restore_from"] = self.http.get("state")
        attempts = prior.get("attempts", 0) + 1
        self.http["restore"] = {"state": "restoring", "attempts": attempts, "at": time.time()}
        self.state("RESTORING", "恢复启动配置：清除覆盖、恢复 HttpBootUri、撤销本任务凭据。")
        result = {
            "state": "running", "attempts": attempts,
            "override_cleared": False, "http_uri_restored": False,
            "override_kept": bool(keep_override),
        }
        errors = []
        original = (self.http.get("snapshot") or {}).get("boot", {})
        if self.written():
            try:
                boot = boot_control.read(self.adapter, device)["data"].get("Boot", {})
                if not keep_override:
                    if boot.get("BootSourceOverrideEnabled") not in (None, "Disabled"):
                        body = profiles.clear_body()
                        self.act(
                            "HTTP_BOOT_OVERRIDE_CLEAR", "clear",
                            lambda: boot_control.patch(self.adapter, device, "", body),
                            readback=lambda _: boot_control.readback_boot(self.adapter, device, body),
                            device=device, kind="boot", expect={"suffix": "", "values": body["Boot"]},
                            before=boot,
                        )
                    result["override_cleared"] = True
                wanted = original.get("HttpBootUri")
                current = boot.get("HttpBootUri")
                if wanted in (None, ""):
                    # Originally empty: never write "" blindly. Nothing to do when already
                    # empty; else try null first, and only a provable rejection (400, NotSent)
                    # falls back to "". An unknown result is never retried.
                    if current not in (None, ""):
                        self._clear_http_uri(device, boot)
                elif current != wanted:
                    body = {"Boot": {"HttpBootUri": wanted}}
                    self.act(
                        # Distinct action type: an unknown earlier override write must not
                        # block restoring (the BMC is read first, then this single PATCH).
                        "HTTP_BOOT_OVERRIDE_CLEAR", "restore_uri",
                        lambda: boot_control.patch(self.adapter, device, "", body),
                        readback=lambda _: boot_control.read(self.adapter, device)["data"].get("Boot", {}).get("HttpBootUri") == wanted,
                        device=device, kind="boot", expect={"suffix": "", "values": {"HttpBootUri": wanted}},
                        before=boot,
                    )
                result["http_uri_restored"] = True
            except (HttpAttention, HttpBlocked, RuntimeError, ValueError) as error:
                errors.append(str(error)[:200])
        else:
            result.update(override_cleared=True, http_uri_restored=True, note="未写入 BMC")
        if keep_override:
            result["tokens_revoked"] = {"claim": False, "note": "安装器运行中，凭据保留至过期"}
        else:
            result["tokens_revoked"] = self.revoke()
        try:
            spec = self.profile["bios_http"] if self.profile else None
            if spec:
                after = self.read(device, device["redfish_system"] + "/Bios").get("Attributes", {})
                result["nwsk006_after"] = after.get(spec["attr"])
                if result["nwsk006_after"] != spec["on"]:
                    result["warning"] = "BIOS HTTP 开关在装机后不再为开启。"
            order = self.read(device, device["redfish_system"]).get("Boot", {}).get("BootOrder", [])
            result["bootorder_head"] = order[:1]
        except (RuntimeError, ValueError):
            pass
        result["state"] = "failed" if errors else "restored"
        if errors:
            result["errors"] = errors
        elif not keep_override:
            # The BMC was read back clean: unknown boot writes are no longer a recovery concern.
            for key in [k for k, e in self.http.get("pending_writes", {}).items() if e.get("kind") == "boot"]:
                self.http["pending_writes"].pop(key)
        self.http["restore"] = result
        return result

    def gate_passed(self):
        return (
            self.gate_state().get("state") == "authorized"
            or bool(self.http.get("gate") or self.http.get("hdd_once"))
            or self.reached("INSTALLING")
        )

    def close_waits(self):
        """True when an end-task request must first wait for the installer (erase gate passed,
        the running installer cannot be stopped and the override was not yet fully restored)."""
        restore = self.http.get("restore") or {}
        if restore.get("state") == "restored" and not restore.get("override_kept"):
            return False
        if (self.http.get("close_wait") or {}).get("state") == "done":
            return False
        return self.gate_passed()

    def cleanup(self):
        """Best-effort cleanup for cancel/failure; never raises, never repeats a recorded one."""
        restore = self.http.get("restore") or {}
        if restore.get("state") == "restored" and not restore.get("override_kept"):
            return
        # After the close wait the installer is over (or the cap expired): restore everything.
        waited = (self.http.get("close_wait") or {}).get("state") == "done"
        gate_passed = self.gate_passed() and not waited
        try:
            self.profile = self.profile or profiles.PROFILES.get(
                self.http.get("profile"), profiles.PROFILES["generic"]
            )
            device = self.device()
            self.restore(device, keep_override=gate_passed)
        except Exception as error:  # blocked device lookup etc.
            self.http["restore"] = {
                "state": "failed", "errors": [str(error)[:200]],
                "attempts": (self.http.get("restore") or {}).get("attempts", 0),
            }
            try:
                if not gate_passed:
                    self.http["restore"]["tokens_revoked"] = self.revoke()
            except Exception:
                pass

    # -- close after the erase gate ---------------------------------------------------------
    CLOSE_POLL = 15
    CLOSE_MIN_WAIT = 900

    def close_wait_deadline(self):
        """Cap for waiting on the installer: ``http_install.close_wait_seconds`` when set, else
        the install budget the task already carries (gate pass + install + ssh timers) but at
        least ``CLOSE_MIN_WAIT`` seconds from now."""
        now = time.time()
        configured = self.cfg().get("close_wait_seconds")
        if configured:
            return now + int(configured)
        return max(float(self.task.get("observation_deadline") or 0), now + self.CLOSE_MIN_WAIT)

    def installer_signal(self, device, wait):
        """Read-only: why the installer is over, or ``None`` while it may still be writing."""
        if wait.get("from_state") in ORDER and ORDER.index(wait["from_state"]) >= ORDER.index("WAIT_SSH"):
            return "任务已进入首启验收阶段，安装器已结束。"
        try:
            events = observations(self.adapter, self.store, self.task)
        except (OSError, ValueError, KeyError):
            events = {}
        if events.get("failed"):
            return "安装器已通过签名事件报告失败并停止。"
        if events.get("shutdown") and not wait.get("installer_reported"):
            wait["installer_reported"] = time.time()
            self.ex.event(
                self.task, self.task.get("stage", "install"),
                "安装器已回报收尾并退出；继续等待主机按 Hdd/Once 重启（只读观察）。",
            )
        try:
            system = boot_control.read(self.adapter, device)["data"]
        except (RuntimeError, ValueError, OSError, KeyError, TypeError):
            return None  # unreadable is never "finished"
        power = system.get("PowerState")
        if power == "Off":
            return "主机已关机，安装器已停止。"
        hdd = self.http.get("hdd_once") or {}
        override = (system.get("Boot") or {}).get("BootSourceOverrideEnabled")
        if hdd.get("readback") and power == "On" and override == "Disabled":
            return "启动覆盖 Hdd/Once 已被消耗，主机已重启离开安装器。"
        if not hdd.get("readback") and wait.get("installer_reported") and (
            time.time() - wait["installer_reported"] >= 300
        ):
            return "安装器已回报退出，且超过 300 秒宽限（Hdd/Once 未能读回，无法观察覆盖消耗）。"
        return None

    def await_installer_end(self):
        """Read-only wait before the usual restore. No acceptance, no restart, no write."""
        task = self.task
        wait = self.http.get("close_wait")
        if not wait:
            now = time.time()
            wait = self.http["close_wait"] = {
                "state": "waiting",
                "started_at": now,
                "deadline": self.close_wait_deadline(),
                "from_state": self.http.get("state"),
                "reason": "擦盘门闩已通过，安装器可能仍在写盘且无法中止；只读观察至安装器结束或超时，之后才恢复启动配置并释放设备。",
            }
            (task.get("close_request") or {}).update(state="closing", wait_until=wait["deadline"])
            self.state(
                "CLOSING",
                "结束任务：" + wait["reason"] + "最迟等到 "
                + local_iso(wait["deadline"]) + "。",
            )
        if self.http.get("state") != "CLOSING":
            self.http["state"] = "CLOSING"
            self.save()
        self.profile = self.profile or profiles.PROFILES.get(
            self.http.get("profile"), profiles.PROFILES["generic"]
        )
        device = self.device()
        outcome = None
        while outcome is None:
            signal = self.installer_signal(device, wait)
            if signal:
                outcome = ("signal", signal)
            elif time.time() >= wait["deadline"]:
                outcome = ("timeout", "等待安装器结束已达上限，安装器状态未知；仍按现有流程恢复启动配置。")
            else:
                self.save()
                time.sleep(self.CLOSE_POLL)
        wait.update(state="done", ended_at=time.time(), outcome=outcome[0], detail=outcome[1])
        self.ex.event(task, task.get("stage", "install"), "结束任务：" + outcome[1] + "开始恢复启动配置并释放设备。")

    def cancel(self, task):
        """Cooperative close: before the gate, undo what we wrote.  After the gate the running
        installer cannot be stopped: wait read-only until it is over (or the cap), then restore
        the override and HttpBootUri; only then does the caller release the device."""
        if self.close_waits():
            self.await_installer_end()
        self.cleanup()
        self.save()
        if (self.http.get("restore") or {}).get("state") != "restored":
            raise RuntimeError("；".join((self.http.get("restore") or {}).get("errors", [])) or "恢复启动配置失败")

    # -- driver entry -------------------------------------------------------------------------
    def run(self):
        from pxeye.installation.executor import Console, TaskCloseRequested

        ex, task = self.ex, self.task
        self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        console = None
        try:
            ex.check_close_requested(task)
            task["status"] = "running"
            self.http.setdefault("attempt", self.attempt())
            device = self.device()
            self.preflight(device)
            if not self.reached("ARMED"):
                ex.event(task, "planning", "HTTP 装机：不写 NICo，不同步设备规划到 NICo。")
                iso_text = self.materials(device)
                self.configure(device, iso_text)
                self.arm(device)
            known = self.folder / "known_hosts"
            try:
                console = Console(self.adapter, device, self.folder)
                console.attach()
            except OSError:
                console = NullConsole()
            if not self.reached("REBOOT_SENT"):
                if self.http["state"] in ("BIOS_PREP", "OVERRIDE_SET"):
                    raise HttpAttention("上次中断发生在写入过程中，结果未知；不重放，需人工核对。")
                self.boot(device)
            if not self.reached("INSTALLING"):
                self.wait_boot(device, console)
            if not self.reached("WAIT_SSH"):
                initial, trusted_key = self.wait_install(device, console, self.folder, known)
            else:
                initial = task.get("initial")
                trusted_key = None
                if known.exists():
                    trusted_key = " ".join(known.read_text().split()[1:3])
            self.state("VERIFYING", "HTTP 装机：验收与普通重启验证。")

            def restore_before_complete():
                # S10H runs while the task is still ``running`` (device lease held); the task
                # becomes ``completed`` only after this returns without error.
                result = self.restore(device, keep_override=False)
                if result["state"] != "restored":
                    raise RuntimeError(
                        "装机验收已通过，但恢复启动配置失败："
                        + "；".join(result.get("errors", []))
                        + "（任务保持待处理，验收结果已保留）"
                    )
                hdd = self.http.get("hdd_once") or {}
                if hdd.get("error"):
                    raise RuntimeError(
                        "装机验收已通过，但门闩后的 Hdd/Once 写入失败（%s）；不自动重试，请人工核对。" % hdd["error"]
                    )

            ex.finish(
                task, device, console, self.folder, known, trusted_key, initial, 0,
                before_complete=restore_before_complete,
            )
            self.http["state"] = "DONE"
            self.save()
        except TaskCloseRequested:
            ex.finish_close_requested(task)
        except Exception as error:
            self.fail(error)
        finally:
            if console:
                console.detach()

    def fail(self, error):
        task, ex = self.task, self.ex
        # Restore/revoke from the persisted write history first, then record the failure state
        # (so the replaced sub-state can no longer hide that an override was applied).
        self.cleanup()
        if isinstance(error, HttpBlocked):
            self.http["state"] = "BLOCKED"
        elif self.http.get("state") not in ("GATE_REFUSED", "BLOCKED"):
            self.http["state"] = "NEEDS_ATTENTION"
        task["status"] = "needs_attention"
        task["error"] = str(error)
        for key in ("resume_available", "prepare_available", "retry_available", "restart_available"):
            task[key] = False
        ex.event(task, task.get("stage", "preflight"), "任务需要处理：" + str(error))
