"""Site-level install mode (``nico`` | ``http``), frozen into each task at creation.

This module owns ``data/config/site-install-mode.json``.  It deliberately does not
share storage or apply pipeline with ``site-boot-network.json`` (switching the install
mode must never rewrite Kea/Unbound).

Public surface (consumed by tasks, executor, site explorer, gateway):

* ``snapshot(adapter)``  -> ``{mode, revision, source, explicit, site_policy, ...}``; the only
  place that may read the live site mode.
* ``task_mode(task)``    -> frozen mode of a task; missing field means ``"nico"`` (old tasks).
* ``task_fields(adapter)`` -> dict to merge into a new task (``install_mode``,
  ``install_mode_revision``, ``install_mode_snapshot``).
* ``site_policy(adapter)`` -> ``{forbid_site_explorer, forbid_nico_mode, require_explicit_mode}``
  from deployment config (``config["site_policy"]``); UI/API never write it.
* ``check_combination(mode, dhcp_mode)``  -> raises ``ModeForbidden`` for ``http`` + ``external``.
* ``check_site_explorer(adapter)``        -> raises ``ModeForbidden`` when explorer may not be enabled.
* ``preview(adapter, target, dhcp_mode=None)`` / ``set_mode(...)`` for the mode file itself.
* ``describe`` / ``evaluate`` / ``switch``: operator page switch.  Only ever rewrites this module's
  mode file; Helm, Core, the PXE service, Site Explorer and credentials stay operator-managed.

Config keys (deployment, all optional): ``install_mode`` (seed when no file exists),
``site_policy.{forbid_site_explorer,forbid_nico_mode,require_explicit_mode}``.
"""

import json
import time
import uuid

from pxeye.common import atomic_json

MODES = ("nico", "http")
DEFAULT_MODE = "nico"
HISTORY_LIMIT = 10


class ModeForbidden(Exception):
    """A request conflicts with the site install mode or site policy (HTTP 409)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def path(adapter):
    return adapter.data / "config" / "site-install-mode.json"


def site_policy(adapter):
    raw = (adapter.config.get("site_policy") or {}) if isinstance(adapter.config, dict) else {}
    return {
        "forbid_site_explorer": bool(raw.get("forbid_site_explorer", False)),
        "forbid_nico_mode": bool(raw.get("forbid_nico_mode", False)),
        "require_explicit_mode": bool(raw.get("require_explicit_mode", False)),
    }


def _load(adapter):
    target = path(adapter)
    if not target.exists():
        return None
    try:
        value = json.loads(target.read_text())
    except (OSError, ValueError):
        raise ModeForbidden(
            "SITE_MODE_UNREADABLE", "站点装机模式记录无法读取，写类动作已拒绝；请检查持久化数据。"
        ) from None
    if not isinstance(value, dict):
        raise ModeForbidden("SITE_MODE_UNREADABLE", "站点装机模式记录格式无效。")
    return value


def snapshot(adapter):
    """Stable view of the current site mode. Absent file: deployment seed, else ``nico``."""
    policy = site_policy(adapter)
    state = _load(adapter)
    current = (state or {}).get("current") or {}
    if current:
        mode = current.get("mode")
        if mode not in MODES:
            raise ModeForbidden("SITE_MODE_UNREADABLE", "站点装机模式记录无效。")
        result = {
            "mode": mode,
            "revision": current.get("revision"),
            "source": current.get("source", "operator"),
            "explicit": True,
            "since": current.get("since"),
            "actor": current.get("actor"),
        }
    else:
        seed = adapter.config.get("install_mode") if isinstance(adapter.config, dict) else None
        if seed:
            if seed not in MODES:
                raise ModeForbidden("SITE_MODE_UNREADABLE", "部署配置的站点装机模式无效。")
            result = {
                "mode": seed,
                "revision": "deployment:" + seed,
                "source": "deployment",
                "explicit": True,
            }
        else:
            result = {
                "mode": DEFAULT_MODE,
                "revision": "default",
                "source": "default",
                "explicit": False,
            }
    result["site_policy"] = policy
    return result


def task_mode(task):
    """Frozen mode of a task; tasks created before this field existed are native."""
    mode = (task or {}).get("install_mode") or DEFAULT_MODE
    return mode if mode in MODES else DEFAULT_MODE


def task_fields(adapter):
    """Fields to merge into a new task. Rejects creation the site policy forbids."""
    snap = snapshot(adapter)
    check_policy(snap)
    return {
        "install_mode": snap["mode"],
        "install_mode_revision": snap["revision"],
        "install_mode_snapshot": snap,
    }


def check_policy(snap):
    policy = snap["site_policy"]
    if policy["forbid_nico_mode"] and snap["mode"] == "nico":
        raise ModeForbidden("SITE_POLICY", "本站点策略禁止 NICo 原生装机模式。")
    if policy["require_explicit_mode"] and not snap["explicit"]:
        raise ModeForbidden("SITE_POLICY", "本站点要求显式设置装机模式，当前未设置。")


def check_combination(mode, dhcp_mode):
    if mode == "http" and dhcp_mode == "external":
        raise ModeForbidden(
            "SITE_MODE_COMBINATION", "HTTP 引导装机与外部 DHCP 的组合尚未验证，本期不支持。"
        )


def check_site_explorer(adapter):
    snap = snapshot(adapter)
    if snap["site_policy"]["forbid_site_explorer"]:
        raise ModeForbidden("SITE_POLICY", "本站点策略禁止开启站点发现。")
    if snap["mode"] == "http":
        raise ModeForbidden("SITE_MODE_HTTP", "HTTP 引导装机模式下不可开启站点发现。")


def preview(adapter, target, dhcp_mode=None):
    """Blockers for switching to ``target``; empty list means no static blocker."""
    snap = snapshot(adapter)
    blockers = []
    if target not in MODES:
        blockers.append({"code": "INVALID_MODE", "message": "目标装机模式无效。"})
        return {"from": snap["mode"], "to": target, "blockers": blockers}
    if target == "nico" and snap["site_policy"]["forbid_nico_mode"]:
        blockers.append({"code": "SITE_POLICY", "message": "本站点策略禁止 NICo 原生装机模式。"})
    try:
        check_combination(target, dhcp_mode)
    except ModeForbidden as error:
        blockers.append({"code": error.code, "message": error.message})
    if target == snap["mode"]:
        blockers.append({"code": "NO_CHANGE", "message": "站点已处于该装机模式。"})
    return {"from": snap["mode"], "to": target, "blockers": blockers}


def set_mode(
    adapter, target, *, actor, source="operator", switch_id=None, dhcp_mode=None, reason=None
):
    """Persist a new mode (new revision invalidates preflights and grants)."""
    report = preview(adapter, target, dhcp_mode)
    blockers = [b for b in report["blockers"] if b["code"] != "NO_CHANGE"]
    if blockers:
        raise ModeForbidden(blockers[0]["code"], blockers[0]["message"])
    state = _load(adapter) or {}
    history = list(state.get("history") or [])
    if state.get("current"):
        history.append(state["current"])
    current = {
        "from": (state.get("current") or {}).get("mode"),
        "mode": target,
        "revision": uuid.uuid4().hex,
        "source": source,
        "since": time.time(),
        "actor": actor,
        "switch_id": switch_id,
    }
    if reason:
        current["reason"] = reason
    atomic_json(path(adapter), {"current": current, "history": history[-HISTORY_LIMIT:]})
    return snapshot(adapter)


# ---- operator page switch ------------------------------------------------------------------
REASON_LIMIT = 200
_ACTIVE = ("queued", "running", "needs_attention")


def boot_state(adapter):
    """Whether the HTTP boot listener runs and has a public address (never mutated here)."""
    from pxeye.services import http_boot_config

    listener = getattr(adapter, "boot_service", None) is not None
    injected = getattr(getattr(adapter, "boot_service", None), "settings", None)
    address = bool(http_boot_config.public_base_url(adapter, injected)[0])
    return {"listener": listener, "public_base_url": address, "ready": listener and address}


def _dhcp_mode(adapter):
    from pxeye.services.boot_transport import site_boot_snapshot

    try:
        return site_boot_snapshot(adapter)["dhcp_mode"], None
    except ModeForbidden:
        return "external", None
    except (ValueError, OSError):
        return None, {"code": "BOOT_NETWORK_INVALID", "message": "站点引导网络设置无法读取，请先在站点页修复。"}


def active_work(store):
    """Counts of unfinished tasks by status, and unresolved external writes."""
    with store.db() as db:
        rows = db.execute(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE status IN (?,?,?) GROUP BY status", _ACTIVE
        ).fetchall()
    return {r["status"]: r["n"] for r in rows}, len(store.ledger_unresolved())


def evaluate(adapter, store, target, expected_revision=None):
    """Read-only verdict for switching to ``target``. ``allowed`` is False on any blocker."""
    snap = snapshot(adapter)
    dhcp, dhcp_error = _dhcp_mode(adapter)
    report = preview(adapter, target, dhcp)
    blockers = list(report["blockers"])
    warnings, requires = [], []
    if dhcp_error and target == "http":
        blockers.append(dhcp_error)
    counts, unresolved = active_work(store)
    if counts:
        names = {"queued": "排队", "running": "执行中", "needs_attention": "需处理"}
        detail = "、".join("%s %d 个" % (names[k], v) for k, v in counts.items())
        blockers.append(
            {
                "code": "ACTIVE_TASKS",
                "message": "仍有未结束的任务（%s）；请等待完成或先结束这些任务后再切换。" % detail,
            }
        )
    if expected_revision is not None and expected_revision != snap["revision"]:
        blockers.append(
            {"code": "STALE_REVISION", "message": "站点装机模式已被更新，请刷新页面后重新确认。"}
        )
    if unresolved:
        warnings.append("有 %d 条外部写动作结果未确认；切换不会处理它们。" % unresolved)
    boot = boot_state(adapter)
    if target == "http":
        if not boot["ready"]:
            warnings.append(
                "已切换到 HTTP 模式，但还不能装机：BootService 未启用/地址不可达；请先通过部署配置启用。"
            )
        requires += [
            "部署配置启用 BootService 并设置对外可达地址（切换不会修改 Helm 或服务）。",
            "HTTP 模式下站点发现不可开启；切换不会关闭已开启的站点发现。",
        ]
    elif target == "nico":
        warnings.append("NICo 路径仅在提交任务时才执行其自身的高风险写动作；切换本身不写入 NICo。")
        requires += [
            "站点发现 / 自动建机、PXE 服务、凭据与期望机器需另行由运维管理，切换不会启用它们。",
        ]
    return {
        "allowed": not blockers,
        "from": snap["mode"],
        "to": target,
        "revision": snap["revision"],
        "blockers": blockers,
        "warnings": warnings,
        "requires": requires,
        "boot": boot,
    }


def describe(adapter, store):
    """Snapshot plus switch eligibility, for ``GET /api/site/install-mode``."""
    snap = snapshot(adapter)
    other = "http" if snap["mode"] == "nico" else "nico"
    verdict = evaluate(adapter, store, other)
    boot = boot_state(adapter)
    history = (_load(adapter) or {}).get("history") or []
    return snap | {
        "current_mode": snap["mode"],
        "switch_target": other,
        "can_switch": verdict["allowed"],
        "blockers": verdict["blockers"],
        "warnings": verdict["warnings"],
        "requires": verdict["requires"],
        "boot_ready": boot["ready"],
        "boot": boot,
        "history": [
            {k: h.get(k) for k in ("mode", "since", "actor", "reason")} for h in history[-5:]
        ],
    }


def switch(adapter, store, target, expected_revision, confirmation, actor, reason=None):
    """Re-validate and persist. Caller must hold the task coordinator's worker lock."""
    if not isinstance(expected_revision, str) or not expected_revision:
        raise ValueError("请提供当前装机模式版本（expected_revision）。")
    if (
        not isinstance(confirmation, dict)
        or confirmation.get("acknowledged") is not True
        or confirmation.get("target_mode") != target
    ):
        raise ValueError("请确认切换影响后再提交。")
    if reason is not None and (not isinstance(reason, str) or len(reason) > REASON_LIMIT):
        raise ValueError("切换原因最长 %d 字。" % REASON_LIMIT)
    verdict = evaluate(adapter, store, target, expected_revision)
    if not verdict["allowed"]:
        first = verdict["blockers"][0]
        raise ModeForbidden(first["code"], first["message"])
    dhcp, _ = _dhcp_mode(adapter)
    set_mode(
        adapter, target, actor=actor, source="operator", switch_id=uuid.uuid4().hex,
        dhcp_mode=dhcp, reason=(reason or "").strip() or None,
    )
    return describe(adapter, store) | {
        "message": "站点装机模式已切换为 %s。" % ("HTTP 引导装机" if target == "http" else "NICo 原生装机"),
        "warnings": verdict["warnings"],
        "requires": verdict["requires"],
    }
