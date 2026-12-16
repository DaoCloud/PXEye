"""Runtime parameters of the PXEye HTTP BootService (``data/config/http-boot.json``).

This module owns only PXEye-local runtime values that the operator page may change:

* ``public_base_url``       address handed to clients in boot URIs (``http(s)://host[:port]``);
* ``claim_ttl_seconds``     lifetime of a boot claim / erase token (default: derived from timers);
* ``seed_token_ttl_seconds`` lifetime of a seed token minted at grub.cfg dispatch;
* ``enabled_arches``        architectures for which new HTTP claims may be issued.

Deployment-level facts -- whether the listener exists, its port, the Kubernetes Service, Helm
values, NICo DHCP/IPAM/DNS/NTP/Core, PXE and Site Explorer -- are never written here.  Whether
the listener runs is read from ``adapter.boot_service`` only.

Precedence for the public base URL: page (this file) > ``BOOT_SERVICE_PUBLIC_BASE_URL`` env >
``config["boot_service"]["public_base_url"]``.  The other values fall back to the existing
defaults when no record exists.  A saved value takes effect for new requests immediately
(``BootService`` and ``HttpInstaller`` resolve it on every use); nothing is started or stopped.
The URL is only syntax-checked: reachability from machines is not probed here.
"""

import json
import os
import re
import threading
import time
import uuid
from urllib.parse import urlsplit

from pxeye.common import atomic_json

ARCHES = ("aarch64", "x86_64")
FIELDS = ("public_base_url", "claim_ttl_seconds", "seed_token_ttl_seconds", "enabled_arches")
DEFAULT_SEED_TTL = 4 * 3600
CLAIM_TTL_RANGE = (600, 172800)
SEED_TTL_RANGE = (600, 86400)
HISTORY_LIMIT = 10
_LOCK = threading.Lock()

# Always shown, never controlled or probed from this page.
COMMON_SERVICES = (
    ("NICo DHCP / IPAM", "DHCP 与地址管理继续由 NICo 提供"),
    ("NICo DNS / NTP", "DNS 与 NTP 继续由 NICo 提供"),
    ("NICo Core", "Core 连接与管理面保持不变"),
    ("NICo PXE", "NICo PXE 服务独立，本页不启停"),
    ("站点发现 / 自动建机", "HTTP 模式下保持关闭，本页不开启"),
)


class ConfigInvalid(ValueError):
    pass


def path(adapter):
    return adapter.data / "config" / "http-boot.json"


def _load(adapter):
    target = path(adapter)
    if not target.exists():
        return {}
    try:
        value = json.loads(target.read_text())
    except (OSError, ValueError):
        raise ConfigInvalid("HTTP 引导配置记录无法读取；请检查持久化数据。") from None
    if not isinstance(value, dict):
        raise ConfigInvalid("HTTP 引导配置记录格式无效。")
    return value


def runtime(adapter):
    """Saved runtime values (possibly empty); unreadable records are treated as absent."""
    try:
        settings = (_load(adapter).get("current") or {}).get("settings")
    except ConfigInvalid:
        return {}
    return settings if isinstance(settings, dict) else {}


def _deployment_url(adapter, settings=None):
    """Deployment seed: env, then ``boot_service.public_base_url`` (settings win if injected)."""
    cfg = adapter.config.get("boot_service") if isinstance(adapter.config, dict) else None
    seed = (settings or {}).get("public_base_url") or os.environ.get("BOOT_SERVICE_PUBLIC_BASE_URL")
    if seed:
        return str(seed).strip(), "env" if os.environ.get("BOOT_SERVICE_PUBLIC_BASE_URL") else "config"
    return str((cfg or {}).get("public_base_url") or "").strip(), "config"


def public_base_url(adapter, settings=None):
    """``(url_without_trailing_slash, source)``; source in page|env|config|none."""
    saved = str(runtime(adapter).get("public_base_url") or "").strip()
    if saved:
        return saved.rstrip("/"), "page"
    value, source = _deployment_url(adapter, settings)
    return (value.rstrip("/"), source) if value else ("", "none")


def seed_ttl(adapter, settings=None):
    saved = runtime(adapter).get("seed_token_ttl_seconds")
    if isinstance(saved, int) and saved > 0:
        return saved
    return int((settings or {}).get("seed_token_ttl_seconds", DEFAULT_SEED_TTL))


def claim_ttl_override(adapter):
    saved = runtime(adapter).get("claim_ttl_seconds")
    return saved if isinstance(saved, int) and saved > 0 else None


def enabled_arches(adapter):
    saved = runtime(adapter).get("enabled_arches")
    if isinstance(saved, list) and saved and all(a in ARCHES for a in saved):
        return list(saved)
    return list(ARCHES)


def effective(adapter, settings=None):
    url, source = public_base_url(adapter, settings)
    return {
        "public_base_url": url,
        "public_base_url_source": source,
        "claim_ttl_seconds": claim_ttl_override(adapter),
        "claim_ttl_source": "page" if claim_ttl_override(adapter) else "default",
        "seed_token_ttl_seconds": seed_ttl(adapter, settings),
        "enabled_arches": enabled_arches(adapter),
    }


# ---- validation ---------------------------------------------------------------------------
def _url(value):
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > 255:
        raise ConfigInvalid("对外地址格式无效。")
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        parsed.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise ConfigInvalid("对外地址格式无效。") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,255}", parsed.netloc)
    ):
        raise ConfigInvalid("对外地址须为 http(s)://主机[:端口]，不含路径、参数与账号。")
    return value


def _ttl(value, label, bounds):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigInvalid("%s须为整数秒。" % label)
    if not bounds[0] <= value <= bounds[1]:
        raise ConfigInvalid("%s须在 %d–%d 秒之间。" % (label, *bounds))
    return value


def validate(body):
    """Normalize the editable fields; unknown or malformed input raises ``ConfigInvalid``."""
    if not isinstance(body, dict) or set(body) - set(FIELDS):
        raise ConfigInvalid("请求包含不支持的配置项。")
    arches = body.get("enabled_arches", list(ARCHES))
    if (
        not isinstance(arches, list)
        or not arches
        or any(a not in ARCHES for a in arches)
        or len(set(arches)) != len(arches)
    ):
        raise ConfigInvalid("允许的架构须为 aarch64 / x86_64 的非空子集。")
    return {
        "public_base_url": _url(body.get("public_base_url")),
        "claim_ttl_seconds": _ttl(body.get("claim_ttl_seconds"), "声明有效期", CLAIM_TTL_RANGE),
        "seed_token_ttl_seconds": _ttl(body.get("seed_token_ttl_seconds"), "seed 令牌有效期", SEED_TTL_RANGE),
        "enabled_arches": [a for a in ARCHES if a in arches],
    }


# ---- readiness ----------------------------------------------------------------------------
def material_summary(adapter):
    """Local OS rows whose HTTP boot materials are complete, per architecture (no RPC)."""
    need = {"iso", "kernel", "initrd", "shim", "grub"}
    ready = {a: 0 for a in ARCHES}
    directory = adapter.data / "config" / "operating-systems"
    for item in directory.glob("*.json") if directory.is_dir() else []:
        try:
            row = json.loads(item.read_text())
        except (OSError, ValueError):
            continue
        names = {m.get("name") for m in row.get("materials", []) if isinstance(m, dict)}
        arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(
            str(row.get("architecture")).lower(), str(row.get("architecture")).lower()
        )
        if row.get("status") in ("prepared", "registered") and need <= names and arch in ready:
            ready[arch] += 1
    return ready


def readiness(adapter, settings=None):
    """Static checks only; nothing is contacted.  ``ready`` needs every check to pass."""
    listener = getattr(adapter, "boot_service", None) is not None
    url, _ = public_base_url(adapter, settings)
    allowed = enabled_arches(adapter)
    materials = material_summary(adapter)
    usable = sum(materials[a] for a in allowed)
    checks = [
        {
            "id": "listener",
            "label": "BootService 监听已启用",
            "passed": listener,
            "detail": "" if listener else "当前进程没有 BootService；需运维在部署配置中启用 bootService，本页不能启动它。",
        },
        {
            "id": "public_base_url",
            "label": "对外地址已设置",
            "passed": bool(url),
            "detail": url or "请填写客户机可达的 http(s) 地址；PXEye 不探测其可达性。",
        },
        {
            "id": "materials",
            "label": "有可用的 OS 材料",
            "passed": usable > 0,
            "detail": "允许架构下完整材料的 OS 版本：%d 个" % usable
            if usable
            else "没有材料完整（ISO、kernel、initrd、shim、grub）且架构被允许的 OS 版本。",
        },
        {
            "id": "seed_erase",
            "label": "seed / 擦盘门闩端点就绪",
            "passed": listener,
            "detail": "seed 由 BootService 监听提供，擦盘门闩由 PXEye 主服务提供。"
            if listener
            else "依赖 BootService 监听。",
        },
    ]
    blockers = [{"code": c["id"].upper(), "message": c["detail"] or c["label"]} for c in checks if not c["passed"]]
    return {"ready": not blockers, "checks": checks, "blockers": blockers, "materials": materials}


# ---- views / mutations --------------------------------------------------------------------
def describe(adapter, store=None):
    from pxeye.services import install_mode

    state = _load(adapter)
    current = state.get("current") or {}
    listener = getattr(adapter, "boot_service", None) is not None
    service_settings = getattr(getattr(adapter, "boot_service", None), "settings", None) or {}
    report = readiness(adapter, service_settings)
    claims = None
    if store is not None:
        try:
            with store.db() as db:
                claims = {
                    r["state"]: r["n"]
                    for r in db.execute("SELECT state, COUNT(*) AS n FROM boot_claims GROUP BY state")
                }
        except Exception:  # statistics are optional; never fail the page for them
            claims = None
    mode = install_mode.snapshot(adapter)["mode"]
    return {
        "revision": current.get("revision") or "default",
        "saved": bool(current),
        "updated_at": current.get("since"),
        "actor": current.get("actor"),
        "install_mode": mode,
        "listener_present": listener,
        "service": {
            "enabled": listener,
            "port": service_settings.get("port") if listener else None,
            "managed_by": "部署配置（Helm）；本页只读",
        },
        "settings": effective(adapter, service_settings),
        "saved_settings": current.get("settings") or {},
        "limits": {
            "claim_ttl_seconds": list(CLAIM_TTL_RANGE),
            "seed_token_ttl_seconds": list(SEED_TTL_RANGE),
            "seed_token_default": DEFAULT_SEED_TTL,
            "arches": list(ARCHES),
        },
        "boot_ready": report["ready"],
        "checks": report["checks"],
        "blockers": report["blockers"],
        "materials": report["materials"],
        "claims": claims,
        "common_services": [
            {"name": n, "policy": "unchanged", "status": "not_changed_by_this_page", "detail": d}
            for n, d in COMMON_SERVICES
        ],
        "history": [
            {k: h.get(k) for k in ("since", "actor", "changes")}
            for h in (state.get("history") or [])[-5:]
        ],
        "notes": [
            "本页只保存 PXEye 本地运行参数；不会创建或修改 Kubernetes Service、Helm 值、NICo DHCP、PXE、DNS 或站点发现。",
            "对外地址仅做格式校验，不探测网络可达性。",
        ],
    }


def preview(adapter, body, expected_revision=None):
    state = _load(adapter)
    revision = (state.get("current") or {}).get("revision") or "default"
    blockers = []
    try:
        values = validate(body)
    except ConfigInvalid as error:
        values, blockers = None, [{"code": "INVALID", "message": str(error)}]
    if expected_revision is not None and expected_revision != revision:
        blockers.append({"code": "STALE_REVISION", "message": "HTTP 引导配置已被更新，请刷新页面后重试。"})
    before = runtime(adapter)
    changes = (
        [k for k in FIELDS if values.get(k) != before.get(k) and (values.get(k) or before.get(k))]
        if values
        else []
    )
    warnings = []
    if getattr(adapter, "boot_service", None) is None:
        warnings.append("BootService 当前未启用：配置会保存为期望值，但仍不能装机，需运维通过部署配置启用。")
    if values and values["public_base_url"]:
        warnings.append("对外地址仅做格式校验，请自行确认客户机可达，且与 BootService 实际监听一致。")
    if values and "claim_ttl_seconds" in changes:
        warnings.append("声明有效期仅影响此后新建的声明。")
    return {
        "allowed": not blockers,
        "revision": revision,
        "values": values,
        "changes": changes,
        "blockers": blockers,
        "warnings": warnings,
    }


def save(adapter, body, expected_revision, confirmation, actor):
    if not isinstance(expected_revision, str) or not expected_revision:
        raise ConfigInvalid("请提供当前配置版本（expected_revision）。")
    if not isinstance(confirmation, dict) or confirmation.get("acknowledged") is not True:
        raise ConfigInvalid("请确认保存影响后再提交。")
    with _LOCK:
        report = preview(adapter, body, expected_revision)
        if report["blockers"]:
            raise ConfigInvalid(report["blockers"][0]["message"])
        state = _load(adapter)
        history = list(state.get("history") or [])
        if state.get("current"):
            history.append(state["current"])
        current = {
            "revision": uuid.uuid4().hex,
            "since": time.time(),
            "actor": actor,
            "settings": report["values"],
            "changes": report["changes"],
        }
        atomic_json(path(adapter), {"current": current, "history": history[-HISTORY_LIMIT:]})
    return {"message": "HTTP 引导运行参数已保存（仅 PXEye 本地配置）。", "warnings": report["warnings"]}
