"""Versioned installation defaults. Saving profiles never calls hardware APIs."""

import copy
import json
import re
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from pxeye.common import atomic_json, digest
from pxeye.persistence.store import get_store
from pxeye.services.os_library import OS_REVISION_VERSION, os_revision
from pxeye.installation.storage_policy import (
    normalize_storage,
    storage_label,
    selection_label,
    apply_partition_layout,
)
from pxeye.installation.profile_template import apply_software_install, generic_ubuntu
from pxeye.installation.custom_files import (
    normalize_custom_files,
    apply_custom_files,
    MAX_FILES,
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    RESERVED,
)

OVERRIDABLE = ("os_id", "username", "login_mode", "authorized_keys", "credential")


class InstallProfiles:
    def __init__(self, adapter, store=None):
        self.adapter = adapter
        self.store = store or get_store(adapter.data / "console.sqlite3")

    def creation_default(self, architecture):
        """Return an unsaved generic draft, without site files or hardware identities."""
        if architecture not in ("x86_64", "aarch64"):
            raise ValueError("安装方案架构仅支持 x86_64 或 aarch64。")
        row = {
            "id": "",
            "family_id": "",
            "version": 1,
            "name": "Ubuntu Server",
            "description": "",
            "status": "draft",
            "active": False,
            "managed": True,
            "architecture": architecture,
            "network_mode": "flat",
            "os_release": "",
            "ssh_user": "operator",
            "dns": "",
            "timezone": "UTC",
            "dns_checks": [],
            "http_checks": [],
            "baseline_file": "",
            "allocation": {},
            "legacy_os": False,
            "settings": {
                "os_id": "",
                "username": "operator",
                "login_mode": "password",
                "authorized_keys": [],
                "timezone": "UTC",
                "ntp": [],
                "packages": [],
                "apt": {},
                "dns_checks": [],
                "http_checks": [],
                "allow_overrides": dict.fromkeys(OVERRIDABLE, True),
                "storage": normalize_storage(),
                "gpu_environment_check": False,
                "custom_files": [],
            },
            "template": generic_ubuntu(None, "operator", "", "UTC", ""),
        }
        context = self.adapter.data / "config" / "site-network-context.json"
        try:
            saved = json.loads(context.read_text()) if context.exists() else {}
        except (OSError, ValueError, TypeError):
            saved = {}
        tenant = saved.get("tenant_organization_id")
        vpc = saved.get("vpc_id")
        if tenant and vpc:
            row["allocation"] = {
                "tenant": {"tenant_organization_id": tenant},
                "network": {"auto_config": {"vpc_id": {"value": vpc}}},
            }
        return row

    def import_legacy(self):
        """Import initial templates once at application bootstrap, never in list reads."""
        with self.store.db() as db:
            for p in self.adapter.config.get("first_install_profiles", []):
                if db.execute("SELECT 1 FROM install_profiles WHERE id=?", (p["id"],)).fetchone():
                    continue
                path = self.adapter.secrets / p["baseline_file"]
                if not path.exists():
                    continue
                template = json.loads(path.read_text())
                ai = yaml.safe_load(template["user_data"])["autoinstall"]
                settings = {
                    "os_id": (template.get("variant") or {}).get("OperatingSystemId", ""),
                    "username": ai["identity"]["username"],
                    "login_mode": "password" if ai["ssh"].get("allow-pw") else "key",
                    "authorized_keys": ai["ssh"].get("authorized-keys", []),
                    "timezone": ai.get("user-data", {}).get("timezone", p["timezone"]),
                    "ntp": ai.get("user-data", {}).get("ntp", {}).get("servers", []),
                    "packages": ai.get("packages", []),
                    "apt": ai.get("apt", {}),
                    "dns_checks": p.get("dns_checks", []),
                    "http_checks": p.get("http_checks", []),
                    "allow_overrides": dict.fromkeys(OVERRIDABLE, True),
                }
                row = copy.deepcopy(p) | {
                    "managed": True,
                    "family_id": p["id"],
                    "version": 1,
                    "status": "published",
                    "active": True,
                    "description": "",
                    "settings": settings,
                    "template": template,
                    "legacy_os": True,
                    "created_at": time.time(),
                }
                self.put(db, row)

    def rows(self):
        with self.store.db() as db:
            return [json.loads(r["data"]) for r in db.execute("SELECT data FROM install_profiles")]

    def get(self, key, *, executable=True):
        with self.store.db() as db:
            row = db.execute("SELECT data FROM install_profiles WHERE id=?", (key,)).fetchone()
        if not row:
            matches = [
                p for p in self.adapter.config.get("first_install_profiles", []) if p["id"] == key
            ]
            if len(matches) != 1:
                raise ValueError("安装方案不存在。")
            return copy.deepcopy(matches[0])
        p = json.loads(row["data"])
        # Frozen runs may finish after a profile is disabled; new preflights cannot.
        from pxeye.services.device_plans import EXECUTING

        if executable and not EXECUTING.get() and (p["status"] != "published" or not p["active"]):
            raise ValueError("安装方案未发布或已停用，请在设备规划中选择可用版本。")
        return p

    @staticmethod
    def revision(row):
        return digest({k: v for k, v in row.items() if k not in ("checked", "export_error")})

    def public(self, row):
        settings = copy.deepcopy(row["settings"])
        settings.pop("login_ref", None)
        settings.pop("allow_overrides", None)
        settings["storage"] = normalize_storage(settings.get("storage"))
        settings["gpu_environment_check"] = False
        settings.setdefault("custom_files", [])
        allocation = row.get("allocation", {})
        vpc = allocation.get("network", {}).get("auto_config", {}).get("vpc_id", "")
        return {
            k: row[k]
            for k in (
                "id",
                "family_id",
                "version",
                "name",
                "description",
                "status",
                "active",
                "architecture",
                "network_mode",
                "os_release",
            )
        } | {
            "settings": settings,
            "vpc_id": vpc.get("value", "") if isinstance(vpc, dict) else vpc,
            "tenant_organization_id": allocation.get("tenant", {}).get(
                "tenant_organization_id", ""
            ),
            "custom_files_policy": {
                "max_files": MAX_FILES,
                "max_file_bytes": MAX_FILE_BYTES,
                "max_total_bytes": MAX_TOTAL_BYTES,
                "reserved_paths": RESERVED,
            },
            "ssh_user": settings["username"],
            "revision": self.revision(row),
            "password_present": bool(row["settings"].get("login_ref")),
            "references": self.references(row["id"]) if row["id"] else {"devices": [], "tasks": 0},
            "layout": storage_label(settings["storage"]),
            "disk_selection": selection_label(settings["storage"]),
            "boot_mode": "UEFI",
            "software_mode": "online"
            if settings.get("apt") or settings.get("packages")
            else "offline",
            "validation": row.get("checked"),
            "evidence": "技术配置；实机适用范围以独立安装回执为准",
        }

    def list(self):
        return {
            "profiles": [
                self.public(r)
                for r in sorted(self.rows(), key=lambda r: (r["name"], -r["version"], r["id"]))
            ],
            "creation_defaults": [
                self.public(self.creation_default(architecture)) | {"revision": ""}
                for architecture in ("x86_64", "aarch64")
            ],
        }

    def selectable(self):
        migrated = {p["id"] for p in self.rows()}
        return [
            self.public(p) for p in self.rows() if p["status"] == "published" and p["active"]
        ] + [
            copy.deepcopy(p)
            for p in self.adapter.config.get("first_install_profiles", [])
            if p["id"] not in migrated
        ]

    def references(self, key):
        with self.store.db() as db:
            devices = [
                r["serial"]
                for r in db.execute("SELECT serial,data FROM device_plans")
                if json.loads(r["data"]).get("intent", {}).get("profile_id") == key
            ]
            tasks = sum(
                json.loads(r["data"]).get("profile") == key
                for r in db.execute("SELECT data FROM tasks")
            )
        return {"devices": devices, "tasks": tasks}

    @staticmethod
    def put(db, row):
        db.execute(
            "INSERT OR REPLACE INTO install_profiles VALUES (?,?)", (row["id"], json.dumps(row))
        )

    def export(self, row):
        # DB is authoritative. Export failure is reported separately.
        try:
            atomic_json(
                self.adapter.data / "config" / "install-profiles" / (digest(row["id"]) + ".json"),
                row,
            )
            return None
        except OSError:
            return "数据库已保存；配置文件导出失败，请检查存储。"

    def normalize(self, config, previous):
        fields = {
            "name",
            "description",
            "os_id",
            "username",
            "login_mode",
            "password",
            "credential_action",
            "authorized_keys",
            "timezone",
            "ntp",
            "packages",
            "apt",
            "dns_checks",
            "http_checks",
            "allow_overrides",
            "storage",
            "gpu_environment_check",
            "custom_files",
            "architecture",
            "vpc_id",
            "tenant_organization_id",
        }
        if not isinstance(config, dict) or set(config) - fields:
            raise ValueError("方案含未知配置。")
        if config.get("architecture", previous["architecture"]) != previous["architecture"]:
            raise ValueError("已有方案或其副本不能修改架构，请新建方案。")
        s = copy.deepcopy(previous["settings"])
        name, description = (
            config.get("name", previous["name"]),
            config.get("description", previous.get("description", "")),
        )
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > 100
            or not isinstance(description, str)
            or len(description) > 1000
        ):
            raise ValueError("请填写有效方案名称和说明。")
        for k in fields - {
            "name",
            "description",
            "password",
            "credential_action",
            "architecture",
            "vpc_id",
            "tenant_organization_id",
        }:
            if k in config:
                s[k] = copy.deepcopy(config[k])
        if type(s.get("gpu_environment_check", False)) is not bool:
            raise ValueError("GPU 环境检查开关必须为布尔值。")
        # Retired: the field stays for stored profiles, exports and task records,
        # but a profile can no longer turn the check on.
        s["gpu_environment_check"] = False
        s["custom_files"] = normalize_custom_files(s.get("custom_files", []))
        # Reject template collisions at save time as well as publish/render time.
        template_ai = yaml.safe_load(previous["template"]["user_data"])["autoinstall"]
        apply_custom_files(template_ai, s["custom_files"])
        if s.get("os_id"):
            try:
                s["os_id"] = str(uuid.UUID(s["os_id"]))
            except (ValueError, AttributeError, TypeError):
                raise ValueError("OS版本ID无效。") from None
        if s.get("username") and (
            not isinstance(s["username"], str)
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", s["username"])
            or s["username"] == "root"
        ):
            raise ValueError("请使用有效的普通 OS 用户名。")
        if s["login_mode"] not in ("password", "key"):
            raise ValueError("登录方式无效。")
        try:
            ZoneInfo(s["timezone"])
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise ValueError("时区无效。") from None
        for k in ("authorized_keys", "ntp", "packages", "dns_checks", "http_checks"):
            if (
                not isinstance(s[k], list)
                or len(s[k]) > 100
                or any(
                    not isinstance(x, str)
                    or not x
                    or len(x) > 2048
                    or any(c in x for c in "\n\r\x00")
                    for x in s[k]
                )
            ):
                raise ValueError("方案列表字段格式无效：" + k)
        if any(
            not re.fullmatch(
                r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp\d+) [A-Za-z0-9+/=]+(?: .*?)?", k
            )
            for k in s["authorized_keys"]
        ):
            raise ValueError("SSH 公钥格式无效。")
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9_]+)?", x) for x in s["packages"]):
            raise ValueError("软件包名称无效。")
        for k in ("ntp", "dns_checks"):
            if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,252}", x) for x in s[k]):
                raise ValueError("域名或地址无效。")
        from urllib.parse import urlsplit

        for x in s["http_checks"]:
            u = urlsplit(x)
            if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
                raise ValueError("检查 URL 必须为不含凭据的 HTTP/HTTPS 地址。")
        # Only a supported APT mirror schema is editable, never arbitrary commands.
        if not isinstance(s["apt"], dict) or set(s["apt"]) - {
            "geoip",
            "preserve_sources_list",
            "primary",
            "security",
        }:
            raise ValueError("APT 只支持镜像源配置。")
        for k in ("geoip", "preserve_sources_list"):
            if k in s["apt"] and not isinstance(s["apt"][k], bool):
                raise ValueError("APT 开关需为布尔值。")
        for k in ("primary", "security"):
            if k in s["apt"]:
                if not isinstance(s["apt"][k], list) or not s["apt"][k]:
                    raise ValueError("APT镜像格式无效。")
                for entry in s["apt"][k]:
                    if (
                        not isinstance(entry, dict)
                        or set(entry) != {"arches", "uri"}
                        or not isinstance(entry["arches"], list)
                        or not entry["arches"]
                        or any(a not in ("default", "amd64", "arm64") for a in entry["arches"])
                    ):
                        raise ValueError("APT镜像格式无效。")
                    u = urlsplit(entry["uri"])
                    if (
                        u.scheme not in ("http", "https")
                        or not u.hostname
                        or u.username
                        or u.password
                    ):
                        raise ValueError("APT镜像地址无效。")
        s["allow_overrides"] = dict.fromkeys(OVERRIDABLE, True)
        s["storage"] = normalize_storage(s.get("storage"))
        password = config.get("password", "")
        if not isinstance(password, str):
            raise ValueError("密码格式无效。")
        action = config.get("credential_action", "keep")
        if action not in ("keep", "clear"):
            raise ValueError("凭据动作无效。")
        if (
            action == "clear"
            or s["username"] != previous["settings"]["username"]
            or s["login_mode"] != previous["settings"]["login_mode"]
        ):
            s.pop("login_ref", None)
        if password:
            if (
                not s["username"]
                or not 8 <= len(password) <= 128
                or any(c in password for c in "\n\r\x00")
            ):
                raise ValueError("先填写用户名；密码需为8–128字符且无换行。")
            from pxeye.services.device_config import DeviceConfig

            DeviceConfig(self.adapter, None).save_login(s, s["username"], password)
        return name.strip(), description, s

    @staticmethod
    def allocation(config, previous):
        """Edit explicit Flat allocation references, leaving unrelated options intact."""
        allocation = copy.deepcopy(previous.get("allocation", {}))
        if "vpc_id" in config:
            vpc = config["vpc_id"]
            if not isinstance(vpc, str):
                raise ValueError("VPC ID 格式无效。")
            vpc = vpc.strip()
            if vpc:
                try:
                    vpc = str(uuid.UUID(vpc))
                except ValueError:
                    raise ValueError("VPC ID 格式无效。") from None
                if previous["network_mode"] != "flat":
                    raise ValueError("仅 Flat 安装方案支持设置 VPC ID。")
                allocation.setdefault("network", {}).setdefault("auto_config", {})["vpc_id"] = {
                    "value": vpc
                }
            else:
                allocation.get("network", {}).get("auto_config", {}).pop("vpc_id", None)
        if "tenant_organization_id" in config:
            tenant = config["tenant_organization_id"]
            if (
                not isinstance(tenant, str)
                or len(tenant) > 255
                or any(c in tenant for c in "\n\r\x00")
            ):
                raise ValueError("租户 ID 格式无效。")
            tenant = tenant.strip()
            if tenant:
                allocation.setdefault("tenant", {})["tenant_organization_id"] = tenant
            else:
                allocation.get("tenant", {}).pop("tenant_organization_id", None)
        return allocation

    def save(self, body):
        if set(body) != {"id", "revision", "source_id", "config"}:
            raise ValueError("方案保存字段不完整。")
        if not isinstance(body["config"], dict):
            raise ValueError("方案配置格式无效。")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if body["id"]:
                old = self.get(body["id"], executable=False)
                if old.get("status") != "draft" or body["revision"] != self.revision(old):
                    raise ValueError("只能编辑当前草稿；已发布版本请创建新版本。")
            else:
                source = (
                    self.get(body["source_id"], executable=False)
                    if body["source_id"]
                    else self.creation_default(body["config"].get("architecture", "x86_64"))
                )
                if not source.get("managed") or source["network_mode"] != "flat":
                    raise ValueError("请选择已支持的通用Flat方案作为基础。")
                old = copy.deepcopy(source)
                old.update(
                    id=str(uuid.uuid4()),
                    family_id=str(uuid.uuid4()),
                    version=1,
                    status="draft",
                    active=False,
                    created_at=time.time(),
                )
                if body["revision"]:
                    raise ValueError("新草稿不能携带旧版本。")
            allocation = self.allocation(body["config"], old)
            name, description, settings = self.normalize(body["config"], old)
            row = old | {
                "name": name,
                "description": description,
                "settings": settings,
                "status": "draft",
                "active": False,
                "legacy_os": False,
                "allocation": allocation,
            }
            row.pop("checked", None)
            self.put(db, row)
        error = self.export(row)
        return self.public(row) | {"export_error": error}

    def new_version(self, body):
        if set(body) != {"id", "revision"}:
            raise ValueError("版本字段无效。")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = self.get(body["id"], executable=False)
            if old.get("status") != "published" or body["revision"] != self.revision(old):
                raise ValueError("请刷新后从已发布版本创建新版本。")
            versions = [r["version"] for r in self.rows() if r["family_id"] == old["family_id"]]
            row = copy.deepcopy(old) | {
                "id": str(uuid.uuid4()),
                "version": max(versions) + 1,
                "status": "draft",
                "active": False,
                "legacy_os": False,
            }
            row.pop("checked", None)
            self.put(db, row)
        self.export(row)
        return self.public(row)

    def check(self, key):
        p = self.get(key, executable=False)
        s = p["settings"]
        problems = []
        if not s["os_id"]:
            problems.append("请选择默认 OS。")
        if not s["username"]:
            problems.append("请填写 OS 用户名。")
        if problems:
            return {"passed": False, "problems": problems, "os_record": None}
        os_record = None
        try:
            os_record = self.compatible_os(s["os_id"], p)
            template = self.template(p)
            ai = yaml.safe_load(template["user_data"])["autoinstall"]
            if len([x for x in ai["storage"]["config"] if x["type"] == "disk"]) != 1:
                raise ValueError("安装方案必须仅声明一个系统盘。")
        except (ValueError, RuntimeError, OSError) as error:
            problems.append(str(error))
        return {"passed": not problems, "problems": problems, "os_record": os_record}

    def compatible_os(self, key, profile):
        from pxeye.services.os_library import OSLibrary

        o = OSLibrary(self.adapter).usable(key, profile["architecture"])
        if o.get("installer") != "ubuntu-server":
            raise ValueError("OS与Ubuntu autoinstall方案不兼容，请选择兼容方案。")
        return o

    def action(self, body, action):
        expected = {"id", "revision"} | ({"active"} if action == "active" else set())
        if set(body) != expected:
            raise ValueError("方案操作字段无效。")
        checked = self.check(body["id"]) if action == "publish" else None
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            p = self.get(body["id"], executable=False)
            if self.revision(p) != body["revision"]:
                raise ValueError("方案版本已变化，请刷新。")
            if action == "publish":
                if p["status"] != "draft" or not checked["passed"]:
                    raise ValueError("方案检查未通过：" + "；".join(checked["problems"]))
                o = checked["os_record"]
                p.update(
                    status="published",
                    active=True,
                    os_release=o["os_release"],
                    architecture=o["architecture"],
                    checked={"passed": True, "at": time.time(), "kind": "technical"},
                    os_revision=os_revision(o),
                    os_revision_v=OS_REVISION_VERSION,
                )
                p.update(
                    ssh_user=p["settings"]["username"],
                    timezone=p["settings"]["timezone"],
                    dns_checks=p["settings"]["dns_checks"],
                    http_checks=p["settings"]["http_checks"],
                )
            elif action == "active":
                if p["status"] != "published" or not isinstance(body["active"], bool):
                    raise ValueError("仅已发布方案支持启用/停用。")
                p["active"] = body["active"]
            elif action == "delete":
                refs = self.references(p["id"])
                if p["status"] != "draft" or refs["devices"] or refs["tasks"]:
                    raise ValueError("仅无引用草稿可以删除。")
                db.execute("DELETE FROM install_profiles WHERE id=?", (p["id"],))
                path = (
                    self.adapter.data / "config" / "install-profiles" / (digest(p["id"]) + ".json")
                )
                path.unlink(missing_ok=True)
                return {"status": "deleted"}
            self.put(db, p)
        return self.public(p) | {"export_error": self.export(p)}

    def template(self, p):
        s = p["settings"]
        result = copy.deepcopy(p["template"])
        ai = yaml.safe_load(result["user_data"])["autoinstall"]
        old = ai["identity"]["username"]
        ai["identity"].update(username=s["username"], password="!")
        ai["ssh"]["authorized-keys"] = copy.deepcopy(s["authorized_keys"])
        ai["ssh"]["allow-pw"] = s["login_mode"] == "password"
        ai["late-commands"] = [
            c.replace(old + " ALL=", s["username"] + " ALL=") for c in ai.get("late-commands", [])
        ]
        ai["timezone"] = s["timezone"]
        ai.setdefault("user-data", {}).update(
            timezone=s["timezone"], ntp={"enabled": bool(s["ntp"]), "servers": s["ntp"]}
        )
        apply_custom_files(ai, s.get("custom_files", []))
        apply_software_install(ai, s["packages"], s["apt"])
        if "storage" in s:
            apply_partition_layout(ai, s["storage"])
        result["variant"] = {"OperatingSystemId": s["os_id"]}
        result["user_data"] = "#cloud-config\n" + yaml.safe_dump(
            {"autoinstall": ai}, sort_keys=False
        )
        result["run_provisioning_instructions_on_every_boot"] = False
        return result

    def resolve(self, intent, *, require=False):
        if not intent.get("profile_id"):
            if require:
                raise ValueError("请先在设备规划选择安装方案。")
            return {"values": {}, "sources": {}, "problems": ["尚未选择安装方案"]}
        p = self.get(intent["profile_id"], executable=require)
        if not p.get("managed"):
            return {"values": intent, "sources": {}, "problems": [], "profile": p}
        s = p["settings"]
        modes = intent.get("override_modes")
        if modes is None:
            modes = {k: "override" if intent.get(k) else "inherit" for k in OVERRIDABLE}
            modes["credential"] = "override" if intent.get("login_ref") else "inherit"
        values, sources, problems = {}, {}, []
        for k in OVERRIDABLE:
            mode = modes.get(k, "inherit")
            target = "login_ref" if k == "credential" else k
            values[target] = intent.get(target) if mode == "override" else s.get(target)
            sources[target] = "设备覆盖" if mode == "override" else "方案 v" + str(p["version"])
        values.update(
            timezone=s["timezone"],
            dns_checks=s["dns_checks"],
            http_checks=s["http_checks"],
        )
        # Retired check: versions published with it enabled no longer request it.
        # Tasks already created keep their own frozen value.
        values["gpu_environment_check"] = False
        if require:
            if problems:
                raise ValueError("；".join(problems))
            if (
                not values["username"]
                or values["login_mode"] == "password"
                and not values.get("login_ref")
                or values["login_mode"] == "key"
                and not values.get("authorized_keys")
            ):
                raise ValueError("请补齐最终OS登录账户与密码/公钥。")
            if values.get("login_ref") and values["login_mode"] == "password":
                cred = json.loads(
                    (
                        self.adapter.data
                        / "config"
                        / "logins"
                        / (str(uuid.UUID(values["login_ref"])) + ".json")
                    ).read_text()
                )
                if cred["username"] != values["username"]:
                    raise ValueError("OS凭据与最终用户名不同，请为设备设置密码。")
            if values["os_id"] != s["os_id"] or not p.get("legacy_os"):
                o = self.compatible_os(values["os_id"], p)
                if values["os_id"] == s["os_id"] and p.get("os_revision") != os_revision(o):
                    if p.get("os_revision_v") != OS_REVISION_VERSION:
                        raise ValueError("方案由旧版本发布，需重新发布一次。")
                    raise ValueError("方案引用的 OS 安装材料已变化，请发布新版本。")
        return {
            "values": values,
            "sources": sources,
            "problems": problems,
            "profile": p,
            "profile_revision": digest(p["settings"]),
        }
