"""Immutable installation media, bounded upload and native NICo OS definitions."""

import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from pxeye.common import atomic_json, digest, value_id
from pxeye.services.initrd_probe import PROBE_VERSION


class _NoProbeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def ubuntu_boot_parameters(iso_url, *, serial_console=True, host_boot=True):
    value = (
        "ip=dhcp BOOTIF=01-${netX/mac:hexhyp} autoinstall cloud-config-url=/dev/null url="
        + iso_url
        + " ds=nocloud-net;s=${tenant-cloudinit-url}"
    )
    if host_boot:
        value += (
            " host_boot_expected_machine_id=${host_boot_expected_machine_id}"
            " host_boot_generation=${host_boot_generation} host_boot_token=${host_boot_token}"
        )
    # The generic kernel-initrd template defines ${console} from Core's hardware value.
    return value + (
        " console=tty0 console=${console},115200n8 initrd=initrd" if serial_console else ""
    )


# Kernel parameter that carries the ISO URL in HTTP boot mode.  ``url=`` is understood by every
# casper but is also consumed by cloud-init (which then downloads the ISO again); ``iso-url=`` is
# casper-only.  These two names are the ONLY place the rendered parameter name comes from.
ISO_PARAM_DEFAULT = "url"
ISO_PARAM_PREFERRED = "iso-url"
ISO_POLICIES = ("auto", "force_url")
_PROBE_LOCK = threading.RLock()  # row read-modify-write of capability fields across instances
_PROBING = set()


# Boot-parameter state kept OUT of the OS record.  These fields change at run time (probe results,
# the automatic "iso-url unavailable" marker, the operator switch); the OS record is hashed into
# published profiles (``os_revision``), so writing them there would invalidate every profile that
# references the OS.  They live in ``<data>/config/boot-capabilities/<os_id>.json`` instead.
BOOT_STATE_FIELDS = ("boot_capabilities", "iso_url_unavailable", "iso_param_policy")


def capabilities_current(row):
    """True when the stored probe result was produced by the current detection rules.

    ``row`` is an OS record merged with its boot state (``OSLibrary.boot_view``).
    """
    return (row.get("boot_capabilities") or {}).get("probe_version") == PROBE_VERSION


def iso_param_choice(row, iso_url=None):
    """``(parameter name, reason)`` for the grub.cfg ISO URL of an OS record.

    ``iso-url`` only when the OS's own initrd was positively detected (by the current rules, with
    the recorded casper glob) to understand it, the value about to be rendered matches that glob
    (shell ``case`` semantics), the OS is not marked unavailable and the operator did not force
    ``url=``.  Everything else (no probe yet, unknown, failed, non-casper, old rule version, no
    recorded glob, glob mismatch) is the default ``url``.  ``iso_url`` is the complete URL that
    will be rendered; the OS library listing passes a representative one.
    """
    if (row.get("iso_param_policy") or "auto") == "force_url":
        return ISO_PARAM_DEFAULT, "forced_url"
    if row.get("iso_url_unavailable"):
        return ISO_PARAM_DEFAULT, "unavailable"
    caps = row.get("boot_capabilities") or {}
    globs = caps.get("iso_url_globs")
    if caps.get("iso_url") == "supported" and capabilities_current(row) and isinstance(globs, list) and globs:
        if iso_url is None:
            iso_url = "http://pxeye.invalid/m/%s/install.iso" % row.get("id", "")
        if any(isinstance(g, str) and fnmatch.fnmatchcase(iso_url, g) for g in globs):
            return ISO_PARAM_PREFERRED, "detected"
        return ISO_PARAM_DEFAULT, "glob_mismatch"
    return ISO_PARAM_DEFAULT, "default"


# HTTP boot (scope "http") materials extracted from the ISO. They are served by the PXEye
# BootService under /m/<os_id>/<name>, never registered with native NICo.
HTTP_MATERIAL_FILES = {
    "shim": "shim.efi",
    "grub": "grub.efi",
    "nocloud_user_data": "nocloud-user-data",
    "nocloud_meta_data": "nocloud-meta-data",
}
HTTP_MATERIAL_SOURCES = {
    "aarch64": {"shim": "bootaa64.efi", "grub": "grubaa64.efi"},
    "x86_64": {"shim": "bootx64.efi", "grub": "grubx64.efi"},
}
# ISO 9660/Rock Ridge paths are case-sensitive; Ubuntu ISOs use lower-case /efi/boot
# (observed on aarch64), some media use /EFI/boot. Try lower-case first.
HTTP_EFI_DIRS = ("/efi/boot", "/EFI/boot", "/EFI/BOOT")
HTTP_NOCLOUD_SOURCES = {
    "nocloud_user_data": "/nocloud/user-data",
    "nocloud_meta_data": "/nocloud/meta-data",
}


def native_materials(row):
    """Materials NICo knows about (kernel/initrd as artifacts); excludes the ISO and http scope."""
    return [
        m
        for m in row.get("materials", [])
        if m.get("name") != "iso" and m.get("scope") != "http"
    ]


def nico_materials(row):
    """Materials the native preflight HEADs and hashes (ISO, kernel, initrd); not http scope."""
    return [m for m in row.get("materials", []) if m.get("scope") != "http"]


# Algorithm version of ``os_revision``.  Published profiles record it next to the value so that a
# mismatch can be explained: same version = the install materials really changed; older or
# missing = published by an earlier algorithm, republish once.  Not a compatibility layer.
OS_REVISION_VERSION = 2


def install_identity(row):
    """What the installed system is, and nothing else.

    Only stable, content-derived facts: OS id, architecture, installer type, OS release and, per
    install material (ISO, kernel, initrd, shim, grub, nocloud seed, ...), its name, size and
    sha256.  The ISO sha256 pins the media, the per-material hashes pin what is actually served.
    Deliberately NOT included: URLs and file paths (site/mode addressing), status, timestamps,
    errors, pending operations, NICo registration (``native_*``), boot capabilities / ISO
    parameter policy (runtime, per-mode boot behaviour), name/owner/source metadata.  The value is
    therefore identical in HTTP and NICo mode and survives registration, probing and any
    ``OSLibrary.save()``; it changes only if the materials themselves change.
    """
    return {
        "id": row.get("id"),
        "architecture": row.get("architecture"),
        "installer": row.get("installer"),
        "os_release": row.get("os_release"),
        "materials": sorted(
            (
                {"name": m.get("name"), "size": m.get("size"), "sha256": m.get("sha256")}
                for m in row.get("materials", [])
            ),
            key=lambda m: str(m["name"]),
        ),
    }


def os_revision(row):
    """Digest stored in published profiles and compared at preflight (see ``install_identity``)."""
    return digest(install_identity(row))


class OSLibrary:
    def __init__(self, adapter, recover=False, store=None):
        self.adapter = adapter
        self.store = store
        self.directory = adapter.data / "config" / "operating-systems"
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_directory = adapter.data / "config" / "boot-capabilities"
        self.settings = adapter.config.get("os_library", {})
        self.root = Path(self.settings.get("directory", adapter.data / "os-library"))
        self.lock = threading.RLock()
        for path in self.directory.glob("*.json") if recover else []:
            row = json.loads(path.read_text())
            if row["status"] in ("importing", "preparing", "registering"):
                row.update(
                    status="needs_attention",
                    error="服务重启；请核对材料或 NICo 登记结果，未自动重放。",
                )
                atomic_json(path, row)

    def read(self, key):
        key = str(uuid.UUID(key))
        path = self.directory / (key + ".json")
        if not path.exists():
            raise ValueError("OS 版本不存在。")
        return json.loads(path.read_text())

    def save(self, row):
        row["updated_at"] = time.time()
        atomic_json(self.directory / (row["id"] + ".json"), row)

    def public(self, row):
        out = {
            k: v for k, v in row.items() if k != "owner" and k not in BOOT_STATE_FIELDS
        } | {"revision": digest(row)}  # the revision stays that of the record itself
        return out | self.boot_state(row)

    # ---- boot-parameter state (side files; never touches the OS record) ----------------------
    @staticmethod
    def initrd_sha(row):
        return next(
            (m.get("sha256") for m in row.get("materials", []) if m.get("name") == "initrd"), None
        )

    def state_path(self, key):
        return self.state_directory / (str(uuid.UUID(key)) + ".json")

    def state_read(self, row):
        """The side file of ``row``.  Fields an older version wrote into the OS record are copied
        over once (the record itself is left untouched)."""
        path = self.state_path(row["id"])
        with _PROBE_LOCK:
            try:
                state = json.loads(path.read_text())
                if isinstance(state, dict):
                    return state
            except FileNotFoundError:
                pass
            except (ValueError, OSError):
                return {"version": 1}
            state = {"version": 1}
            legacy = {k: row[k] for k in BOOT_STATE_FIELDS if row.get(k)}
            if legacy:
                caps = legacy.get("boot_capabilities") or {}
                state.update(legacy)
                state["initrd_sha256"] = (caps.get("evidence") or {}).get("initrd_sha256") or self.initrd_sha(row)
                atomic_json(path, state)
            return state

    def state_mutate(self, key, change):
        """Re-read the record, apply ``change(state)`` to its side file and save it atomically."""
        with _PROBE_LOCK:
            row = self.read(key)
            state = dict(self.state_read(row))
            change(state)
            state["version"] = 1
            atomic_json(self.state_path(row["id"]), state)
            return row, state

    def boot_state(self, row):
        """The three boot fields as seen by the API and the render logic.

        Detection results and the marker only count for the initrd they were produced for.
        """
        state = self.state_read(row)
        current = self.initrd_sha(row)
        valid = bool(current) and state.get("initrd_sha256") == current
        return {
            "boot_capabilities": state.get("boot_capabilities") if valid else None,
            "iso_url_unavailable": state.get("iso_url_unavailable") if valid else None,
            "iso_param_policy": state.get("iso_param_policy"),
        }

    def boot_view(self, row):
        """The OS record merged with its boot state, for ``iso_param_choice`` and display only."""
        return {k: v for k, v in row.items() if k not in BOOT_STATE_FIELDS} | self.boot_state(row)

    def public_http_status(self):
        """Probe the current public endpoint without RPCs or downloading material bodies."""
        settings = self.adapter.config.get("os_library") or {}
        base = str(settings.get("public_base_url") or "").rstrip("/")
        result = {
            "state": "unconfigured",
            "label": "需要配置",
            "detail": "PXEye 尚未配置安装材料 HTTP 发布地址。",
            "checked_at": time.time(),
            "sample": "",
        }
        if not base:
            return result
        try:
            parsed = urlsplit(base)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("Invalid public material URL")
            parsed.port
        except ValueError:
            return result | {
                "state": "unreachable",
                "label": "配置无效",
                "detail": "PXEye 未发起探测：材料地址须为不含认证信息、查询参数或片段的 HTTP(S) URL。",
            }

        expected_size = None
        for path in sorted(self.directory.glob("*.json")):
            try:
                key = str(uuid.UUID(path.stem))
                row = json.loads(path.read_text())
                if not isinstance(row, dict) or row.get("id") != key:
                    continue
                materials = row.get("materials")
                if not isinstance(materials, list):
                    continue
                for name, filename in (
                    ("kernel", "kernel"),
                    ("initrd", "initrd"),
                    ("iso", "install.iso"),
                ):
                    material = next(
                        (m for m in materials if isinstance(m, dict) and m.get("name") == name),
                        {},
                    )
                    size = material.get("size")
                    if type(size) is int and size > 0 and (self.root / key / filename).is_file():
                        result["sample"] = key + "/" + filename
                        expected_size = size
                        break
                if result["sample"]:
                    break
            except (OSError, ValueError):
                continue

        url = base + "/" + result["sample"]
        result["url"] = url
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoProbeRedirect())
        started = time.monotonic()
        response = None
        try:
            try:
                response = opener.open(urllib.request.Request(url, method="HEAD"), timeout=2.0)
            except urllib.error.HTTPError as error:
                response = error
            status = response.code
            result["status_code"] = status
            if not result["sample"]:
                result.update(
                    state="unverified",
                    label="待验证材料",
                    detail=f"从 PXEye 发起目录 HEAD，HTTP {status}；暂无已发布材料可验证，目录可能不提供列表。",
                )
            elif 300 <= status < 400:
                result.update(
                    state="unverified",
                    label="待验证材料",
                    detail=f"从 PXEye 发起材料 HEAD，HTTP {status}；未跟随重定向，无法确认材料可下载。",
                )
            elif status in {405, 501}:
                result.update(
                    state="unverified",
                    label="待验证材料",
                    detail=f"从 PXEye 发起材料 HEAD，HTTP {status}；服务未支持 HEAD，尚未验证材料可下载。",
                )
            elif not 200 <= status < 300:
                result.update(
                    state="unreachable",
                    label="材料访问失败",
                    detail=f"从 PXEye 发起材料 HEAD，返回 HTTP {status}；材料当前无法访问。",
                )
            else:
                try:
                    length = int(response.headers.get("Content-Length", ""))
                except (TypeError, ValueError):
                    length = None
                if length is None:
                    result.update(
                        state="unverified",
                        label="待验证材料",
                        detail=f"从 PXEye 发起材料 HEAD，HTTP {status}；未提供有效材料长度，尚未确认材料可下载。",
                    )
                elif length != expected_size:
                    result.update(
                        state="unreachable",
                        label="材料长度不符",
                        detail=f"从 PXEye 发起材料 HEAD，HTTP {status}；响应长度与发布记录不符。",
                    )
                else:
                    result.update(
                        state="reachable",
                        label="材料可达",
                        detail=f"从 PXEye 发起材料 HEAD，HTTP {status} 且长度匹配；仍需从装机网络验证。",
                    )
        except (OSError, ValueError, HTTPException):
            result.update(
                state="unreachable",
                label="探测失败",
                detail="从 PXEye 发起的材料 HTTP 探测失败；请检查端点、连接及 TLS 配置。",
            )
        finally:
            result["latency_ms"] = round((time.monotonic() - started) * 1000)
            if response is not None:
                response.close()
        return result

    def http_mode(self):
        """True when the site is in HTTP boot mode; an unreadable record counts as not http."""
        from pxeye.services import install_mode

        try:
            return install_mode.snapshot(self.adapter)["mode"] == "http"
        except install_mode.ModeForbidden:
            return False

    def publish_enabled(self):
        return bool(self.settings.get("public_base_url")) or self.http_mode()

    def list(self):
        ids = self.adapter.rpc("FindOperatingSystemIds", {}).get("ids", [])
        native = (
            self.adapter.rpc("FindOperatingSystemsByIds", {"ids": ids}).get("operatingSystems", [])
            if ids
            else []
        )
        rows = [self.public(json.loads(p.read_text())) for p in self.directory.glob("*.json")]
        for row in rows:
            row["native"] = next(
                (
                    {
                        "id": value_id(n["id"]),
                        "name": n["name"],
                        "is_active": n.get("isActive", False),
                        "status": n.get("status"),
                    }
                    for n in native
                    if value_id(n["id"]) == row["id"]
                ),
                None,
            )
        known = {r["id"] for r in rows}
        rows += [
            {
                "id": value_id(n["id"]),
                "name": n["name"],
                "status": "external",
                "architecture": "未登记材料",
                "native": {
                    "id": value_id(n["id"]),
                    "is_active": n.get("isActive", False),
                    "status": n.get("status"),
                },
                "materials": [],
            }
            for n in native
            if value_id(n["id"]) not in known
        ]
        usage = self.task_usage()
        http = self.http_mode()
        for row in rows:
            if http and row.get("status") in ("prepared", "registered"):
                name, why = iso_param_choice(row)  # ``row`` is public: record plus boot state
                row["iso_param"] = {"name": name, "reason": why}
            row["usage"] = usage.get(row["id"], [])
            row["disable_reason"] = self.usage_reason(row["usage"])
        return {
            "operating_systems": sorted(rows, key=lambda r: r.get("updated_at", 0), reverse=True),
            "upload_enabled": self.publish_enabled(),
            "max_size": self.settings.get("max_size", 16 * 1024**3),
        }

    def task_usage(self):
        usage = {}
        for task in self.store.incomplete() if self.store else []:
            plan = task.get("installation_plan") or {}
            device = task.get("execution_device") or {}
            ids = {
                plan.get("os_id"),
                (plan.get("effective_config") or {}).get("os_id"),
                device.get("os_id"),
            }
            # Legacy tasks may only identify their OS in the frozen rendered configuration.
            if not any(ids):
                frozen = self.adapter.data / "tasks" / task["id"] / "rendered-os.json"
                if frozen.exists():
                    config = json.loads(frozen.read_text())
                elif device.get("baseline_file"):
                    config = self.adapter.baseline(device)
                else:
                    config = {}
                ids.add((config.get("variant") or {}).get("OperatingSystemId"))
            for key in ids - {None, ""}:
                usage.setdefault(key, []).append(
                    {k: task.get(k) for k in ("id", "device", "status")}
                )
        return usage

    @staticmethod
    def usage_reason(tasks):
        return (
            (
                "此 OS 被活动安装任务引用："
                + "、".join(t["id"] for t in tasks)
                + "。任务结束前不能停用、重新准备或取消此版本。"
            )
            if tasks
            else ""
        )

    def operate(self, action, body, owner):
        # Share only this short resource lock with task reservation, never the installer lifetime lock.
        with self.lock:
            if action != "import":
                key = str(uuid.UUID(body["id"]))
                if action != "activate" or body.get("active") is not True:
                    reason = self.usage_reason(self.task_usage().get(key, []))
                    if reason:
                        raise ValueError(reason)
            if action == "import":
                return self.begin_import(body, owner)
            if action in ("recover", "cancel"):
                return getattr(self, action)(body, owner)
            if action in ("register", "activate"):
                return getattr(self, action)(body)
            raise ValueError("OS 操作无效。")

    def sources(self):
        sources = []
        for source in self.settings.get("sources", []):
            entry = {"id": source["id"], "name": source["name"], "files": []}
            try:
                with os.scandir(source["directory"]) as files:
                    for item in files:
                        if (
                            item.is_symlink()
                            or not item.is_file(follow_symlinks=False)
                            or not item.name.lower().endswith(".iso")
                        ):
                            continue
                        with self.open_source(source["id"], item.name) as stream:
                            info = os.fstat(stream.fileno())
                        if 32768 <= info.st_size <= self.settings.get("max_size", 16 * 1024**3):
                            entry["files"].append(
                                {
                                    "filename": item.name,
                                    "size": info.st_size,
                                    "modified_at": info.st_mtime,
                                    "fingerprint": source_fingerprint(info),
                                }
                            )
                        if len(entry["files"]) >= 1000:
                            entry["note"] = "最多列出 1000 个 ISO；请将来源按目录拆分。"
                            break
                entry["files"].sort(key=lambda f: f["filename"])
            except (OSError, ValueError):
                entry["error"] = "来源目录或文件不可读取，请管理员检查只读挂载及权限后刷新。"
            sources.append(entry)
        return {"sources": sources, "import_enabled": self.publish_enabled()}

    def open_source(self, source_id, filename):
        source = next((s for s in self.settings.get("sources", []) if s["id"] == source_id), None)
        if (
            source is None
            or not isinstance(filename, str)
            or "/" in filename
            or "\\" in filename
            or "\x00" in filename
            or not filename.lower().endswith(".iso")
        ):
            raise ValueError("请选择配置来源目录中的 ISO 文件。")
        directory = os.open(source["directory"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            descriptor = os.open(
                filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
        finally:
            os.close(directory)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise ValueError("来源必须是普通 ISO 文件，不能是链接或设备。")
        return os.fdopen(descriptor, "rb")

    def begin_import(self, body, owner):
        if set(body) != {"name", "source_id", "filename", "fingerprint", "sha256"}:
            raise ValueError("请提供版本名称、来源文件和可选 SHA256。")
        with self.lock:
            if any(
                json.loads(p.read_text())["status"] == "importing"
                for p in self.directory.glob("*.json")
            ):
                raise ValueError("已有服务器 ISO 正在导入，请完成后再导入下一份。")
            try:
                with self.open_source(body["source_id"], body["filename"]) as stream:
                    info = os.fstat(stream.fileno())
                if source_fingerprint(info) != body["fingerprint"]:
                    raise ValueError("来源 ISO 已改变，请刷新并重新选择。")
            except OSError as error:
                raise ValueError("来源 ISO 不可读取，请刷新或检查挂载及权限。") from error
            source = next(s for s in self.settings["sources"] if s["id"] == body["source_id"])
            row = self.begin(
                {
                    "name": body["name"],
                    "size": info.st_size,
                    "filename": body["filename"],
                    "sha256": body["sha256"],
                },
                owner,
            )
            row.pop("revision", None)
            row["owner"] = owner
            row.update(
                status="importing",
                pending_operation="import",
                source={
                    "id": source["id"],
                    "name": source["name"],
                    "filename": body["filename"],
                    "fingerprint": body["fingerprint"],
                },
            )
            self.save(row)
        threading.Thread(
            target=self.copy_source, args=(row,), daemon=True, name="iso-import-" + row["id"]
        ).start()
        return self.public(row)

    def copy_source(self, row):
        try:
            source = row["source"]
            with self.open_source(source["id"], source["filename"]) as stream:
                if source_fingerprint(os.fstat(stream.fileno())) != source["fingerprint"]:
                    raise ValueError("来源 ISO 已改变，请取消此版本并刷新后重新选择。")
                row.update(received=0, status="importing", pending_operation="import")
                deadline = time.monotonic() + 1800
                last_saved = 0
                with (self.root / row["id"] / "install.iso").open("wb") as out:
                    while block := stream.read(8 * 1024**2):
                        if time.monotonic() > deadline:
                            raise ValueError("复制超过 30 分钟截止时间，请检查存储后重新准备。")
                        if row["received"] + len(block) > row["size"]:
                            raise ValueError("来源 ISO 大小已改变，请重新选择。")
                        out.write(block)
                        row["received"] += len(block)
                        if time.monotonic() - last_saved >= 1:
                            self.save(row)
                            last_saved = time.monotonic()
                    out.flush()
                    os.fsync(out.fileno())
                if (
                    row["received"] != row["size"]
                    or source_fingerprint(os.fstat(stream.fileno())) != source["fingerprint"]
                ):
                    raise ValueError("复制期间来源 ISO 已改变，请重新选择。")
            with self.open_source(source["id"], source["filename"]) as current:
                if source_fingerprint(os.fstat(current.fileno())) != source["fingerprint"]:
                    raise ValueError("复制期间来源 ISO 被替换，请重新选择。")
            row.update(status="preparing", pending_operation="prepare")
            self.save(row)
        except Exception as error:
            row.update(
                status="failed",
                error=str(error)
                if isinstance(error, ValueError)
                else "来源 ISO 复制失败；检查只读挂载、权限和材料空间。",
            )
            self.save(row)
            return
        self.extract(row)

    def begin(self, body, owner):
        if set(body) != {"name", "size", "filename", "sha256"}:
            raise ValueError("请提供 OS 名称、ISO 文件及可选 SHA256。")
        if not self.publish_enabled():
            raise ValueError("站点尚未配置原生 PXE 材料目录与外部发布地址。")
        if not isinstance(body["name"], str) or not 1 <= len(body["name"].strip()) <= 100:
            raise ValueError("OS 名称需为 1–100 字符。")
        if type(body["size"]) is not int or not 32768 <= body["size"] <= self.settings.get(
            "max_size", 16 * 1024**3
        ):
            raise ValueError("ISO 大小无效或超过站点上限。")
        if not isinstance(body["filename"], str) or not body["filename"].lower().endswith(".iso"):
            raise ValueError("请选择 ISO 文件。")
        if body["sha256"] and not re.fullmatch("[a-fA-F0-9]{64}", body["sha256"]):
            raise ValueError("SHA256 必须为 64 位十六进制。")
        self.root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.root).free < body["size"] * 2 + 256 * 1024**2:
            raise ValueError("材料目录剩余空间不足，请先扩容或清理已确认不用的材料。")
        row = {
            "id": str(uuid.uuid4()),
            "name": body["name"].strip(),
            "size": body["size"],
            "filename": Path(body["filename"]).name,
            "expected_sha256": body["sha256"].lower(),
            "owner": owner,
            "status": "uploading",
            "received": 0,
            "created_at": time.time(),
            "auto_register": True,
            "materials": [],
        }
        (self.root / row["id"]).mkdir(mode=0o700)
        (self.root / row["id"] / "install.iso").touch(mode=0o644)
        self.save(row)
        return self.public(row)

    def chunk(self, key, owner, offset, stream, length):
        if not 1 <= length <= 8 * 1024**2:
            raise ValueError("分块大小需为 1 字节至 8 MiB。")
        with self.lock:
            row = self.read(key)
            if (
                row["owner"] != owner
                or row["status"] != "uploading"
                or row["received"] != offset
                or offset + length > row["size"]
            ):
                raise ValueError("上传偏移、会话或状态不匹配；请查询已接收位置后继续。")
            path = self.root / row["id"] / "install.iso"
            with path.open("r+b") as out:
                out.seek(offset)
                remaining = length
                while remaining:
                    block = stream.read(min(remaining, 1024**2))
                    if not block:
                        out.truncate(offset)
                        raise ValueError("上传中断，可从本块起点继续。")
                    out.write(block)
                    remaining -= len(block)
                out.truncate(offset + length)
                out.flush()
                os.fsync(out.fileno())
            row["received"] += length
            self.save(row)
            return self.public(row)

    def prepare(self, key, owner):
        with self.lock:
            row = self.read(key)
            if (
                row["owner"] != owner
                or row["status"] != "uploading"
                or row["received"] != row["size"]
            ):
                raise ValueError("ISO 尚未完整上传或请求已发送。")
            row.update(status="preparing", pending_operation="prepare")
            row.pop("error", None)
            self.save(row)
        threading.Thread(target=self.extract, args=(row,), daemon=True, name="iso-" + key).start()
        return self.public(row)

    def extract(self, row):
        folder = self.root / row["id"]
        http_mode = self.http_mode()
        capabilities = None
        public_base = str(self.settings.get("public_base_url") or "").rstrip("/")
        try:
            for name in ("kernel", "initrd", "info.txt", *HTTP_MATERIAL_FILES.values()):
                (folder / name).unlink(missing_ok=True)
            iso = folder / "install.iso"
            checksum = file_sha(iso)
            if row["expected_sha256"] and checksum != row["expected_sha256"]:
                raise ValueError("ISO SHA256 与预期不匹配。")
            subprocess.run(
                [
                    "xorriso",
                    "-osirrox",
                    "on",
                    "-indev",
                    str(iso),
                    "-extract",
                    "/.disk/info",
                    str(folder / "info.txt"),
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )
            info = (folder / "info.txt").read_text().strip()
            if "ubuntu" not in info.lower() or "server" not in info.lower():
                raise ValueError(
                    "此 ISO 未匹配 Ubuntu Server 安装器；需要相应安装器适配后才能启用自动安装。"
                )
            release = re.search(r"(?i)ubuntu(?:[- ]server)?\s+(\d+\.\d+)", info)
            if not release:
                raise ValueError("无法从 ISO 元数据识别 Ubuntu 发行版本。")
            arch = "x86_64" if "amd64" in info else "aarch64" if "arm64" in info else None
            if not arch:
                raise ValueError("无法从 ISO 元数据识别支持的 CPU 架构。")
            for src, dst in [("/casper/vmlinuz", "kernel"), ("/casper/initrd", "initrd")]:
                subprocess.run(
                    [
                        "xorriso",
                        "-osirrox",
                        "on",
                        "-indev",
                        str(iso),
                        "-extract",
                        src,
                        str(folder / dst),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=180,
                )
            materials = []
            for name, filename in [
                ("iso", "install.iso"),
                ("kernel", "kernel"),
                ("initrd", "initrd"),
            ]:
                path = folder / filename
                path.chmod(0o644)
                materials.append(
                    {
                        "name": name,
                        "url": public_base + "/" + row["id"] + "/" + filename,
                        "verification_url": str(
                            self.settings.get("verification_base_url") or public_base
                        ).rstrip("/")
                        + "/"
                        + row["id"]
                        + "/"
                        + filename,
                        "size": path.stat().st_size,
                        "sha256": checksum if name == "iso" else file_sha(path),
                    }
                )
            materials += self.extract_http_materials(iso, folder, arch)
            capabilities = self.run_probe(folder / "initrd", materials) if http_mode else None
            # The service runs with umask 077: chmod explicitly only after immutable files are complete.
            folder.chmod(0o755)
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for material in materials:
                if http_mode:
                    break  # HTTP mode is local: no native publisher dependency; sizes/hashes are from disk
                if material.get("scope") == "http":
                    continue  # served by the PXEye BootService, not by the native HTTP publisher
                for url in {material["verification_url"]}:
                    with client.open(
                        urllib.request.Request(url, method="HEAD"), timeout=30
                    ) as response:
                        if int(response.headers.get("Content-Length", 0)) != material["size"]:
                            raise ValueError("PXE 发布材料长度不匹配。")
            row.pop("pending_operation", None)
            row.update(
                status="prepared",
                architecture=arch,
                os_release=release.group(1),
                iso_info=info,
                installer="ubuntu-server",
                materials=materials,
            )
        except Exception as error:
            row.update(
                status="failed",
                error=str(error)
                if isinstance(error, ValueError)
                else "ISO 读取/提取失败；检查 ISO 格式和站点工具。",
            )
        self.save(row)
        if row["status"] == "prepared":
            # A re-prepared ISO is new material: earlier detection and marker do not carry over
            # (the operator switch does).  Written to the side file, never to the record.
            def renew(state):
                state.pop("iso_url_unavailable", None)
                state["boot_capabilities"] = capabilities
                state["initrd_sha256"] = self.initrd_sha(row)

            try:
                self.state_mutate(row["id"], renew)
            except (ValueError, OSError):
                pass
        if row["status"] == "prepared" and row.get("auto_register") and self.native_register_allowed():
            try:
                self.register({"id": row["id"], "revision": digest(row)})
            except Exception:
                # register persists the exact pending stage; never re-extract or replay here.
                pass

    # ---- boot capabilities (HTTP mode): which ISO parameter this OS's casper understands --------
    def run_probe(self, initrd, materials=()):
        """Probe ``initrd`` in a niced subprocess with a hard timeout; never raises.

        Returns the capability record to store on the OS row.  Anything but a positive,
        parsed detection is ``unknown`` and keeps the default ``url=``.
        """
        limit = int(self.settings.get("initrd_probe_seconds", 600))
        result = {"iso_url": "unknown", "reason": "探测未执行"}
        try:
            done = subprocess.run(
                [sys.executable, "-I", "-m", "pxeye.services.initrd_probe", str(initrd)],
                capture_output=True,
                timeout=limit + 30,
                check=False,
            )
            parsed = json.loads(done.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
            if isinstance(parsed, dict) and parsed.get("iso_url") in ("supported", "unsupported", "unknown"):
                result = parsed
            else:
                result["reason"] = "探测输出无效"
        except subprocess.TimeoutExpired:
            result["reason"] = "探测超过时间上限"
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            result["reason"] = "探测进程失败"
        evidence = {
            k: result.get(k)
            for k in ("segments", "script_path", "script_sha256", "iso_url_arm", "url_arm", "seconds", "initrd_size")
            if result.get(k) is not None
        }
        evidence["initrd_sha256"] = next(
            (m.get("sha256") for m in materials if m.get("name") == "initrd"), None
        )
        return {
            "iso_url": result["iso_url"],
            "detected_at": time.time(),
            "method": "casper-script",
            "probe_version": result.get("probe_version") if isinstance(result.get("probe_version"), int) else 0,
            "iso_url_globs": [str(g)[:200] for g in result.get("iso_url_globs") or [] if isinstance(g, str)][:16],
            "url_globs": [str(g)[:200] for g in result.get("url_globs") or [] if isinstance(g, str)][:16],
            "reason": str(result.get("reason", ""))[:200],
            "evidence": evidence,
        }

    def ensure_capabilities(self, key, force=False):
        """Start a background probe for a prepared HTTP-mode OS that has none yet (deduplicated)."""
        try:
            key = str(uuid.UUID(key))
            row = self.read(key)
        except (ValueError, OSError):
            return False
        try:
            http = self.http_mode()
        except Exception:
            return False
        if row.get("status") not in ("prepared", "registered") or not http:
            return False
        if capabilities_current(self.boot_view(row)) and not force:
            return False  # an older rule version or another initrd is probed again
        with _PROBE_LOCK:
            if key in _PROBING:
                return False
            _PROBING.add(key)
        threading.Thread(target=self._probe_row, args=(key,), daemon=True, name="probe-" + key[:8]).start()
        return True

    def _probe_row(self, key):
        try:
            row = self.read(key)
            initrd = self.root / key / "initrd"
            if not initrd.is_file():
                return
            capabilities = self.run_probe(initrd, row.get("materials", []))
            sha = self.initrd_sha(row)

            def store(state):
                if state.get("initrd_sha256") != sha:
                    state.pop("iso_url_unavailable", None)  # the marker belonged to other material
                state.update(boot_capabilities=capabilities, initrd_sha256=sha)

            self.state_mutate(key, store)
        except (ValueError, OSError):
            pass
        finally:
            with _PROBE_LOCK:
                _PROBING.discard(key)

    def backfill_capabilities(self):
        """Probe every prepared HTTP-mode OS that lacks a current-rule result (one at a time)."""

        def work():
            for path in sorted(self.directory.glob("*.json")):
                try:
                    key = json.loads(path.read_text()).get("id")
                    if key:
                        self.state_read(self.read(key))  # one-time move of fields an older version put in the record
                    if key and self.ensure_capabilities(key):
                        while key in _PROBING:
                            time.sleep(1)
                except (ValueError, OSError):
                    continue

        threading.Thread(target=work, daemon=True, name="probe-backfill").start()

    def set_iso_policy(self, body):
        """Operator override: ``auto`` (default) or ``force_url``."""
        if set(body) != {"id", "policy"} or body["policy"] not in ISO_POLICIES:
            raise ValueError("ISO 参数选项无效。")
        if not self.http_mode():
            raise ValueError("仅 HTTP 引导模式使用 ISO 参数选项。")
        key = str(uuid.UUID(body["id"]))
        row, _ = self.state_mutate(key, lambda st: st.update(iso_param_policy=body["policy"]))
        return self.public(row)

    def redetect(self, body):
        """Clear the "iso-url unavailable" marker and probe again."""
        if set(body) != {"id"}:
            raise ValueError("请选择 OS 版本。")
        if not self.http_mode():
            raise ValueError("仅 HTTP 引导模式使用 ISO 参数检测。")
        key = str(uuid.UUID(body["id"]))
        row = self.read(key)
        if row.get("status") not in ("prepared", "registered"):
            raise ValueError("OS 材料尚未准备完成。")

        def clear(state):
            state.pop("iso_url_unavailable", None)
            state.pop("boot_capabilities", None)

        row, _ = self.state_mutate(key, clear)
        self.ensure_capabilities(key)
        return self.public(row)

    def mark_iso_url_unavailable(self, key, reason, task_id):
        """Automatic, read-only marker set by the install flow; no operator confirmation."""
        marker = {"reason": str(reason)[:300], "at": time.time(), "task_id": task_id}
        row = self.read(key)
        sha = self.initrd_sha(row)

        def mark(state):
            state.update(iso_url_unavailable=marker, initrd_sha256=sha)

        self.state_mutate(key, mark)
        return marker

    @staticmethod
    def extract_http_materials(iso, folder, arch):
        """Best-effort extraction of shim/grub and the ISO's nocloud seed for HTTP boot.

        A missing path is skipped: the OS stays usable for native NICo; the BootService
        refuses to serve a material that is absent from the row.
        """
        sources = {
            name: [f"{d}/{base}" for d in HTTP_EFI_DIRS]
            for name, base in HTTP_MATERIAL_SOURCES.get(arch, {}).items()
        }
        sources |= {name: [path] for name, path in HTTP_NOCLOUD_SOURCES.items()}
        found = []
        for name, candidates in sources.items():
            target = folder / HTTP_MATERIAL_FILES[name]
            src = None
            for candidate in candidates:
                try:
                    subprocess.run(
                        ["xorriso", "-osirrox", "on", "-indev", str(iso), "-extract", candidate, str(target)],
                        check=True,
                        capture_output=True,
                        timeout=120,
                    )
                except (subprocess.SubprocessError, OSError):
                    target.unlink(missing_ok=True)
                    continue
                if target.is_file() and target.stat().st_size > 0:
                    src = candidate
                    break
                target.unlink(missing_ok=True)
            if src is None:
                continue
            target.chmod(0o644)
            found.append(
                {
                    "name": name,
                    "scope": "http",
                    "file": target.name,
                    "source_path": src,
                    "size": target.stat().st_size,
                    "sha256": file_sha(target),
                }
            )
        return found

    def native_register_allowed(self):
        """Auto-registration with NICo only in native mode; http mode keeps the OS local.

        An unreadable mode record fails closed (no automatic NICo write).  A site without an
        explicit mode is native, preserving existing behavior.
        """
        from pxeye.services import install_mode

        try:
            return install_mode.snapshot(self.adapter)["mode"] == "nico"
        except install_mode.ModeForbidden:
            return False

    def register(self, body):
        with self.lock:
            return self._register(body)

    def _register(self, body):
        if set(body) != {"id", "revision"}:
            raise ValueError("请刷新并选择已准备的 OS。")
        row = self.read(body["id"])
        if row["status"] != "prepared" or digest(row) != body["revision"]:
            raise ValueError("材料尚未准备或版本已变化。")
        iso = next(m for m in row["materials"] if m["name"] == "iso")
        request = {
            "id": {"value": row["id"]},
            "name": row["name"],
            "description": row.get("iso_info", row["os_release"]),
            "is_active": False,
            "allow_override": True,
            "phone_home_enabled": False,
            "ipxe_template_id": {"value": "c4b1d4f6-69ba-5f55-90cd-ab2acd002475"},
            "ipxe_template_parameters": [
                {"name": "kernel_params", "value": ubuntu_boot_parameters(iso["url"])}
            ],
            "ipxe_template_artifacts": [
                {"name": m["name"], "url": m["url"], "sha": m["sha256"], "cache_strategy": 1}
                for m in native_materials(row)
            ],
        }
        row.update(status="registering", pending_operation="register")
        self.save(row)
        try:
            ids = {
                value_id(i) for i in self.adapter.rpc("FindOperatingSystemIds", {}).get("ids", [])
            }
            result = (
                self.adapter.rpc("GetOperatingSystem", {"value": row["id"]})
                if row["id"] in ids
                else self.adapter.rpc("CreateOperatingSystem", request)
            )
            if value_id(result.get("id")) != row["id"]:
                raise RuntimeError("OS 登记回执不匹配。")
            native = self.adapter.rpc("GetOperatingSystem", {"value": row["id"]})
            self.verify_native(row, native)
            row["status"] = "registered"
            row.pop("pending_operation", None)
            row.pop("error", None)
            self.save(row)
            return self.public(row)
        except Exception:
            row["status"] = "needs_attention"
            row["error"] = "NICo 登记结果需核对，未自动重试。"
            self.save(row)
            raise

    def verify_native(self, row, native):
        expected = {(m["name"], m["url"], m["sha256"]) for m in native_materials(row)}
        actual = {(m["name"], m["url"], m["sha"]) for m in native.get("ipxeTemplateArtifacts", [])}
        iso = next(m for m in row["materials"] if m["name"] == "iso")
        params = native.get("ipxeTemplateParameters", [])
        # Existing immutable definitions remain valid; never rewrite an OS used by a task.
        allowed = [
            [
                {
                    "name": "kernel_params",
                    "value": ubuntu_boot_parameters(
                        iso["url"], serial_console=serial, host_boot=host_boot
                    ),
                }
            ]
            for serial in (True, False)
            for host_boot in (True, False)
        ]
        if (
            native.get("name") != row["name"]
            or expected != actual
            or value_id(native.get("ipxeTemplateId")) != "c4b1d4f6-69ba-5f55-90cd-ab2acd002475"
            or params not in allowed
        ):
            raise ValueError("NICo记录与同源ISO、kernel/initrd或启动参数不一致，未覆盖原生记录。")

    def activate(self, body):
        if set(body) != {"id", "active"} or type(body["active"]) is not bool:
            raise ValueError("OS 启用参数无效。")
        key = str(uuid.UUID(body["id"]))
        row = self.read(key)
        if row["status"] != "registered":
            raise ValueError("仅允许启用已经完整准备并登记的 OS 版本。")
        result = self.adapter.rpc(
            "UpdateOperatingSystem", {"id": {"value": key}, "is_active": body["active"]}
        )
        if result.get("isActive", False) != body["active"]:
            raise RuntimeError("OS 启用状态读回不匹配。")
        return {"id": key, "active": body["active"]}

    def recover(self, body, owner):
        if set(body) != {"id", "revision"}:
            raise ValueError("请刷新后核对 OS。")
        with self.lock:
            row = self.read(body["id"])
            if digest(row) != body["revision"] or row["owner"] != owner:
                raise ValueError("OS 版本或操作员已变化。")
            if row["status"] not in ("failed", "needs_attention"):
                raise ValueError("该状态无需恢复。")
            if row.get("pending_operation") == "register":
                if self.http_mode():
                    raise ValueError("HTTP 引导装机模式不访问 NICo；请切回 NICo 模式后再核对登记状态。")
                ids = {
                    value_id(i)
                    for i in self.adapter.rpc("FindOperatingSystemIds", {}).get("ids", [])
                }
                if row["id"] in ids:
                    native = self.adapter.rpc("GetOperatingSystem", {"value": row["id"]})
                    self.verify_native(row, native)
                    row["status"] = "registered"
                else:
                    row["status"] = "prepared"
                row.pop("pending_operation", None)
                row.pop("error", None)
                self.save(row)
                return self.public(row)
            if row.get("pending_operation") == "import":
                if any(
                    json.loads(p.read_text())["status"] == "importing"
                    for p in self.directory.glob("*.json")
                ):
                    raise ValueError("已有服务器 ISO 正在导入，请完成后再重新准备。")
                row.update(status="importing")
                row.pop("error", None)
                self.save(row)
                threading.Thread(
                    target=self.copy_source,
                    args=(row,),
                    daemon=True,
                    name="iso-import-" + row["id"],
                ).start()
                return self.public(row)
            if row["received"] != row["size"]:
                raise ValueError("ISO 不完整，请继续上传或取消。")
            row.update(status="preparing", pending_operation="prepare")
            row.pop("error", None)
            self.save(row)
        threading.Thread(
            target=self.extract, args=(row,), daemon=True, name="iso-" + row["id"]
        ).start()
        return self.public(row)

    def cancel(self, body, owner):
        if set(body) != {"id", "revision"}:
            raise ValueError("请刷新后取消未登记上传。")
        with self.lock:
            row = self.read(body["id"])
            if row["owner"] != owner or digest(row) != body["revision"]:
                raise ValueError("OS 版本或操作员已变化。")
            if row["status"] not in ("uploading", "failed", "prepared") and not (
                row["status"] == "needs_attention" and row.get("pending_operation") == "import"
            ):
                raise ValueError("只能取消已停止且未登记的上传；不删除已登记 OS。")
            if self.http_mode():
                # Local-only deletion; registered rows are excluded by the status check above.
                if row.get("pending_operation") == "register":
                    raise ValueError("该版本有未完成的 NICo 登记，请切回 NICo 模式后处理。")
            else:
                ids = {
                    value_id(i)
                    for i in self.adapter.rpc("FindOperatingSystemIds", {}).get("ids", [])
                }
                if row["id"] in ids:
                    raise ValueError("NICo 已有此 OS 记录，不能删除材料。")
            shutil.rmtree(self.root / row["id"])
            (self.directory / (row["id"] + ".json")).unlink()
            self.state_path(row["id"]).unlink(missing_ok=True)
            return {"id": row["id"], "status": "cancelled"}

    def usable(self, key, arch):
        row = self.read(key)
        from pxeye.services import install_mode

        try:
            mode = install_mode.snapshot(self.adapter)["mode"]
        except install_mode.ModeForbidden:
            raise ValueError("站点装机模式无法确认，已拒绝使用此 OS。") from None
        if mode == "http":
            # HTTP mode never talks to NICo: the locally prepared record is the authority.
            if row.get("status") not in ("prepared", "registered") or row.get(
                "architecture"
            ) != arch:
                raise ValueError("目标 OS 材料未准备或架构不兼容。")
            return row
        native = self.adapter.rpc("GetOperatingSystem", {"value": row["id"]})
        if (
            row["status"] != "registered"
            or row.get("architecture") != arch
            or not native.get("isActive")
        ):
            raise ValueError("目标 OS 未启用、材料未准备或架构不兼容。")
        expected = {(m["name"], m["url"], m["sha256"]) for m in native_materials(row)}
        actual = {(m["name"], m["url"], m["sha"]) for m in native.get("ipxeTemplateArtifacts", [])}
        iso_url = next(m["url"] for m in row["materials"] if m["name"] == "iso")
        params = next(
            (
                p.get("value", "")
                for p in native.get("ipxeTemplateParameters", [])
                if p["name"] == "kernel_params"
            ),
            "",
        )
        if (
            expected != actual
            or value_id(native.get("ipxeTemplateId")) != "c4b1d4f6-69ba-5f55-90cd-ab2acd002475"
            or "url=" + iso_url + " " not in params
        ):
            raise ValueError("NICo OS 原生定义与固定材料不同，需重新核对。")
        row["native_revision"] = digest(
            {
                k: native.get(k)
                for k in (
                    "name",
                    "type",
                    "allowOverride",
                    "phoneHomeEnabled",
                    "userData",
                    "ipxeScript",
                    "ipxeTemplateId",
                    "ipxeTemplateParameters",
                    "ipxeTemplateArtifacts",
                    "ipxeTemplateDefinitionHash",
                )
            }
        )
        return row


def file_sha(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024**2), b""):
            result.update(block)
    return result.hexdigest()


def source_fingerprint(info):
    return digest([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])
