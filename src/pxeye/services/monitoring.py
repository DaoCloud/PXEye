"""Runtime configuration of the NICo hardware-health BMC endpoints.

PXEye owns three things here, none of which touch the Helm release:

* a local draft of the BMC endpoint list (``data/config/monitoring.json``, never any password);
* the credential profiles, which live only in a Kubernetes Secret that the health Pod mounts
  (the Pod reloads that file by itself, so a credential change never restarts it);
* the *managed* environment variables of the running hardware-health Deployment.  The endpoint
  list is read once at start-up, so changing it is a partial Deployment patch plus a rolling
  restart.  Every other variable of the container is preserved untouched, and the original
  state of what PXEye changes is snapshotted (``baseline``) so monitoring can be disabled again.

Externally configured endpoints stay outside the draft and history. When both sources
are present, a sidecar merges the read-only Secrets into a memory-backed volume.

The collection state shown to the operator is read back from the service's own ``/metrics`` and
``/telemetry`` pages, see ``HardwareMonitoring.status``.
"""

import base64
import copy
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
import urllib.request

from pxeye.common import atomic_json
from pxeye.deployment.kubernetes import ClusterError

ANNOTATION = "pxeye.daocloud.io/monitoring-revision"
VOLUME = "pxeye-monitoring-credentials"
CREDENTIALS_KEY = "credentials.json"
HISTORY_LIMIT = 10
MAX_ENDPOINTS = 256
MAX_PROFILES = 64
KINDS = ("power_shelf", "switch_bmc", "machine")
CONTAINER_NAMES = ("hardware-health", "nico-hardware-health")

NAME = re.compile(r"[A-Za-z0-9._:-]{1,64}")
USERNAME = re.compile(r"[A-Za-z0-9._@:+-]{1,64}")
MAC = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
K8S_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")

PREFIX = "CARBIDE_HEALTH__"
ENV_ENDPOINTS = PREFIX + "ENDPOINT_SOURCES__STATIC_BMC_ENDPOINTS"
ENV_CREDENTIALS = PREFIX + "ENDPOINT_SOURCES__STATIC_CREDENTIALS_FILE"
# Fixed switches: NICo API must be off (an unreachable API otherwise stops the static endpoints
# from starting), report sinks and the SSE log / leak collectors would write to NICo or open
# subscriptions on the BMC, and the Prometheus sink is what PXEye reads back.
FIXED_ENV = (
    ("ENDPOINT_SOURCES__NICO_API__ENABLED", "false"),
    ("SINKS__HEALTH_REPORT__ENABLED", "false"),
    ("SINKS__RACK_HEALTH_REPORT__ENABLED", "false"),
    ("SINKS__SWITCH_HEALTH_REPORT__ENABLED", "false"),
    ("SINKS__POWER_SHELF_HEALTH_REPORT__ENABLED", "false"),
    ("COLLECTORS__LOGS__ENABLED", "false"),
    ("COLLECTORS__LEAK_DETECTOR__ENABLED", "false"),
    ("SINKS__PROMETHEUS__ENABLED", "true"),
)
MANAGED_ENV = (ENV_ENDPOINTS, ENV_CREDENTIALS) + tuple(PREFIX + name for name, _ in FIXED_ENV)


class MonitoringConflict(ValueError):
    """The page or the cluster changed since the operator last looked (HTTP 409)."""


# ---- validation and TOML rendering -------------------------------------------------------
def toml_string(value):
    """A TOML basic string.  Callers whitelist the content first; this is the second line."""
    if not isinstance(value, str):
        raise ValueError("TOML 字符串必须是文本。")
    escapes = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f"}
    escapes["\r"] = "\\r"
    out = []
    for char in value:
        if char in escapes:
            out.append(escapes[char])
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append("\\u%04X" % ord(char))
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def _safe(value, pattern, label):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(label + "含有不允许的字符。")
    return toml_string(value)


def render_endpoints(endpoints):
    """The ``static_bmc_endpoints`` value: an inline-table array in TOML."""
    rows = []
    for item in endpoints:
        ip = str(ipaddress.ip_address(item["ip"]))
        port = item["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("端口无效。")
        parts = [
            "ip=" + toml_string(ip),
            "port=%d" % port,
            "mac=" + _safe(item["mac"], MAC, "MAC"),
        ]
        if item.get("rack_id"):
            parts.append("rack_id=" + _safe(item["rack_id"], NAME, "机架编号"))
        parts.append(
            "credentials_profile=" + _safe(item["credentials_profile"], NAME, "凭据 profile")
        )
        serial = _safe(item["serial"], NAME, "序列号")
        if item["kind"] == "machine":
            parts.append("machine={serial=%s}" % serial)
            if not item.get("unlabeled_machine"):
                parts.append('labels={pxeye_device_type="server"}')
        elif item["kind"] == "power_shelf":
            parts.append("power_shelf={serial=%s}" % serial)
        elif item["kind"] == "switch_bmc":
            parts.append('switch={serial=%s, endpoint_role="bmc"}' % serial)
        else:
            raise ValueError("端点类型无效。")
        rows.append("{" + ", ".join(parts) + "}")
    return "[" + ", ".join(rows) + "]"


def managed_env(endpoints, mount_path):
    """Every environment variable PXEye sets, as ``{name: value}`` in apply order."""
    env = {
        ENV_ENDPOINTS: render_endpoints(endpoints),
        ENV_CREDENTIALS: mount_path.rstrip("/") + "/" + CREDENTIALS_KEY,
    }
    for name, value in FIXED_ENV:
        env[PREFIX + name] = value
    return env


def env_hash(env):
    return hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()


def normalize_endpoints(rows):
    """``(endpoints, errors)``; errors are ``{id, field, message}`` and never abort the scan."""
    if not isinstance(rows, list):
        raise ValueError("endpoints 必须是列表。")
    if len(rows) > MAX_ENDPOINTS:
        raise ValueError("端点最多 %d 个。" % MAX_ENDPOINTS)
    errors, out = [], []
    seen = {"id": set(), "mac": set(), "address": set()}

    for index, row in enumerate(rows):
        ident = "row-%d" % (index + 1)

        def fail(field, message):
            errors.append({"id": ident, "field": field, "message": message})

        if not isinstance(row, dict):
            fail("", "端点格式无效。")
            continue
        raw_id = row.get("id")
        if isinstance(raw_id, str) and NAME.fullmatch(raw_id):
            ident = raw_id
        elif raw_id not in (None, ""):
            fail("id", "端点标识含有不允许的字符。")
        if ident in seen["id"]:
            fail("id", "端点标识重复。")
        seen["id"].add(ident)

        item = {"id": ident}
        kind = row.get("kind")
        if kind not in KINDS:
            fail("kind", "端点类型必须是 machine、power_shelf 或 switch_bmc。")
        item["kind"] = kind

        try:
            parsed = ipaddress.ip_address(str(row.get("ip") or "").strip())
            if parsed.is_unspecified or parsed.is_multicast or parsed.is_loopback:
                raise ValueError
            item["ip"] = str(parsed)
        except ValueError:
            fail("ip", "IP 地址格式无效。")
            item["ip"] = ""

        port = row.get("port", 443)
        if port in (None, ""):
            port = 443
        if isinstance(port, str) and port.isdigit():
            port = int(port)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            fail("port", "端口必须在 1-65535 之间。")
            port = 0
        item["port"] = port

        mac = row.get("mac")
        if not isinstance(mac, str) or not MAC.fullmatch(mac.strip()):
            fail("mac", "MAC 地址格式应为 02:00:00:00:00:01。")
            item["mac"] = ""
        else:
            item["mac"] = mac.strip().lower()
            if item["mac"] in seen["mac"]:
                fail("mac", "MAC 地址在端点之间重复。")
            seen["mac"].add(item["mac"])
        if item["ip"] and port:
            address = (item["ip"], port)
            if address in seen["address"]:
                fail("ip", "IP 与端口组合重复。")
            seen["address"].add(address)

        for field, label, required in (
            ("serial", "序列号", True),
            ("rack_id", "机架编号", False),
            ("credentials_profile", "凭据 profile", True),
        ):
            value = row.get(field)
            value = value.strip() if isinstance(value, str) else value
            if value in (None, ""):
                if required:
                    fail(field, label + "必填。")
                value = ""
            elif not isinstance(value, str) or not NAME.fullmatch(value):
                fail(field, label + "只能包含字母、数字和 . _ : -，且不超过 64 个字符。")
                value = ""
            item[field] = value
        out.append(item)
    return out, errors


def parse_samples(text):
    """Prometheus text exposition → ``(name, labels, value)``; malformed lines are skipped."""
    sample = re.compile(r"^([A-Za-z_:][A-Za-z0-9_:]*)(?:\{(.*)\})?\s+(\S+)(?:\s+-?\d+)?\s*$")
    label = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"')
    for line in text.splitlines():
        if not line or line[0] == "#":
            continue
        match = sample.match(line)
        if not match:
            continue
        try:
            value = float(match[3])
        except ValueError:
            continue
        labels = {
            key: re.sub(r"\\(.)", lambda m: "\n" if m[1] == "n" else m[1], raw)
            for key, raw in label.findall(match[2] or "")
        }
        yield match[1], labels, value


class HardwareMonitoring:
    def __init__(self, app):
        self.app = app
        self.cluster = app.nico_deployment.cluster
        self.path = app.adapter.data / "config" / "monitoring.json"
        self.lock = threading.RLock()
        self.sleep = time.sleep
        self.clock = time.monotonic
        self.wait_seconds = 90
        self.poll_seconds = 3
        self.state = self._load()
        self.status_lock = threading.Lock()
        self.sampler_wakeup = threading.Event()
        self.observations = {}
        self.last_sample = None
        self.preview_key = secrets.token_bytes(32)

    # ---- configuration and local state ----------------------------------------------------
    def settings(self):
        config = self.app.config.get("monitoring") or {}
        namespace = (
            config.get("namespace")
            or (self.app.config.get("site_boot_network") or {}).get("namespace")
            or self.cluster.namespace
        )
        deployment = str(config.get("deployment") or "nico-nico-hardware-health")
        port = config.get("port", 9009)
        values = {
            "enabled": config.get("enabled", True) is not False,
            "status_poll_seconds": self.state.get(
                "status_poll_seconds", config.get("status_poll_seconds", 300)
            ),
            "namespace": str(namespace),
            "deployment": deployment,
            "service": str(config.get("service") or deployment),
            "port": port if isinstance(port, int) and 0 < port < 65536 else 9009,
            "secret": str(config.get("secret") or "pxeye-health-bmc-credentials"),
            "mount_path": str(config.get("mount_path") or "/run/secrets/pxeye-monitoring"),
        }
        if (
            isinstance(values["status_poll_seconds"], bool)
            or not isinstance(values["status_poll_seconds"], int)
            or not 30 <= values["status_poll_seconds"] <= 3600
        ):
            raise ValueError("硬件监控 status_poll_seconds 必须是 30 到 3600 之间的整数。")
        for key in ("namespace", "deployment", "service", "secret"):
            if not K8S_NAME.fullmatch(values[key]):
                raise ValueError("硬件监控配置中的 %s 不是有效的 Kubernetes 名称。" % key)
        if (
            not re.fullmatch(r"/[A-Za-z0-9._/-]{1,200}", values["mount_path"])
            or ".." in (values["mount_path"])
        ):
            raise ValueError("硬件监控配置中的 mount_path 无效。")
        return values

    def target(self):
        values = self.settings()
        return {
            key: values[key]
            for key in ("namespace", "deployment", "service", "port", "secret", "mount_path")
        }

    def _require_enabled(self):
        values = self.settings()
        if not values["enabled"]:
            raise ValueError("硬件监控功能未启用；请在部署配置 monitoring.enabled 中开启。")
        return values

    def _load(self):
        try:
            value = json.loads(self.path.read_text())
        except (OSError, ValueError):
            value = {}
        value = value if isinstance(value, dict) else {}
        value.setdefault("revision", 0)
        value.setdefault("endpoints", [])
        value.setdefault("applied", None)
        value.setdefault("baseline", None)
        value.setdefault("history", [])
        return value

    def _save(self):
        atomic_json(self.path, self.state)
        self.path.chmod(0o600)
        self.sampler_wakeup.set()

    def _check_revision(self, expected):
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise ValueError("请提供当前配置版本（expected_revision）。")
        if expected != self.state["revision"]:
            raise MonitoringConflict("监控配置已被更新，请刷新页面后重试。")

    @staticmethod
    def _confirm(body, word):
        if body.get("confirmation") != word:
            raise ValueError("请输入确认词 %s 后再提交。" % word)

    def _history(self, entry):
        self.state["history"] = (self.state["history"] + [entry])[-HISTORY_LIMIT:]

    # ---- Kubernetes access ----------------------------------------------------------------
    def _read_secret(self, values):
        secret = self.cluster.get("secrets", values["secret"], values["namespace"])
        if secret is None:
            return None, {}
        raw = (secret.get("data") or {}).get(CREDENTIALS_KEY)
        if not raw:
            return secret, {}
        try:
            profiles = json.loads(base64.b64decode(raw)).get("profiles") or {}
        except (ValueError, AttributeError):
            raise ValueError("凭据 Secret 的内容无法解析；请先修复或删除该 Secret。") from None
        if not isinstance(profiles, dict) or not all(
            isinstance(v, dict) for v in profiles.values()
        ):
            raise ValueError("凭据 Secret 的内容格式无效；请先修复或删除该 Secret。")
        return secret, profiles

    def _write_secret(self, values, secret, profiles):
        if (
            secret
            and (secret["metadata"].get("labels") or {}).get("app.kubernetes.io/managed-by")
            != "pxeye"
        ):
            raise ValueError("已有同名外部凭据，未覆盖。")
        if secret:
            raw = (secret.get("data") or {}).get(CREDENTIALS_KEY)
            if raw and json.loads(base64.b64decode(raw)).keys() != {"profiles"}:
                raise ValueError("凭据文件含有其他配置，未覆盖。")
        payload = base64.b64encode(
            json.dumps({"profiles": profiles}, ensure_ascii=False).encode()
        ).decode()
        try:
            if secret is None:
                self.cluster.create(
                    "secrets",
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "type": "Opaque",
                        "metadata": {
                            "name": values["secret"],
                            "namespace": values["namespace"],
                            "labels": {"app.kubernetes.io/managed-by": "pxeye"},
                        },
                        "data": {CREDENTIALS_KEY: payload},
                    },
                    values["namespace"],
                )
            else:
                self.cluster.patch(
                    "secrets",
                    values["secret"],
                    {
                        "metadata": {"resourceVersion": secret["metadata"].get("resourceVersion")},
                        "data": {CREDENTIALS_KEY: payload},
                    },
                    values["namespace"],
                )
        except ClusterError as error:
            if error.code == 409:
                raise MonitoringConflict("凭据 Secret 刚被其他操作修改，请刷新后重试。") from None
            raise

    @staticmethod
    def _profile_rows(profiles):
        return [
            {
                "name": name,
                "username": str(row.get("username") or ""),
                "credential_present": bool(row.get("username") and row.get("password")),
            }
            for name, row in sorted(profiles.items())
        ]

    def _deployment(self, values):
        row = self.cluster.get("deployments", values["deployment"], values["namespace"])
        if row is None:
            raise ValueError(
                "未找到 hardware-health Deployment（%s/%s）；请确认 NICo 已部署且名称配置正确。"
                % (values["namespace"], values["deployment"])
            )
        return row

    @staticmethod
    def _container_index(containers, preferred=None):
        for wanted in (preferred,) + CONTAINER_NAMES:
            for index, item in enumerate(containers):
                if wanted and item.get("name") == wanted:
                    return index
        return 0

    def _find_container(self, deployment, values, preferred=None):
        containers = (
            deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers")
        )
        if not containers:
            raise ValueError("hardware-health Deployment 没有容器定义。")
        index = self._container_index(containers, preferred or values["deployment"])
        return index, containers[index]

    @staticmethod
    def _upsert(items, entry):
        """Replace the first item of the same name in place, drop repeats, else append."""
        out, placed = [], False
        for item in items:
            if item.get("name") == entry["name"]:
                if not placed:
                    out.append(entry)
                    placed = True
                continue
            out.append(item)
        if not placed:
            out.append(entry)
        return out

    def _credential_volume(self, values, merge):
        if merge:
            # Only the merger mounts these two keys. Keep the original health mount
            # and its file permissions independent of the merger's non-root UID.
            sources = [
                {"secret": {"name": name, "items": [{"key": CREDENTIALS_KEY, "path": path}]}}
                for name, path in (
                    (merge["secret"], "original.json"),
                    (values["secret"], "managed.json"),
                )
            ]
            return {"name": VOLUME, "projected": {"defaultMode": 0o444, "sources": sources}}

        return {"name": VOLUME, "secret": {"secretName": values["secret"], "optional": False}}

    def _credential_mount(self, values):
        return {"name": VOLUME, "mountPath": values["mount_path"], "readOnly": True}

    def _current_managed(self, container):
        return {
            item["name"]: item.get("value") if "value" in item else "<valueFrom>"
            for item in container.get("env") or []
            if item.get("name") in MANAGED_ENV
        }

    def _projection(self, deployment, values, env, merge=None):
        """New containers/volumes carrying the managed env, credential volume and mount."""
        spec = copy.deepcopy(deployment["spec"]["template"]["spec"])
        index, container = self._find_container(deployment, values)
        containers = spec["containers"]
        from pxeye.services.monitoring_external import OUTPUT

        merge = merge or (self.state.get("applied") or {}).get("merge")
        volume = self._credential_volume(values, merge)
        mount = self._credential_mount(values)
        if merge:
            mount["name"] = OUTPUT
        current_volumes = spec.get("volumes") or []
        before = (
            self._current_managed(container) == env,
            any(
                v.get("name") == VOLUME
                and (
                    v.get("projected") == volume["projected"]
                    if merge
                    else v.get("secret", {}).get("secretName") == values["secret"]
                )
                for v in current_volumes
            ),
            any(
                m.get("name") == mount["name"]
                and m.get("mountPath") == values["mount_path"]
                and m.get("readOnly") is True
                for m in container.get("volumeMounts") or []
            ),
            sum(1 for v in current_volumes if v.get("name") == VOLUME) == 1,
            sum(1 for m in container.get("volumeMounts") or [] if m.get("name") == mount["name"])
            == 1,
        )
        target = containers[index]
        items = target.get("env") or []
        for name in MANAGED_ENV:
            items = self._upsert(items, {"name": name, "value": env[name]})
        target["env"] = items
        target["volumeMounts"] = self._upsert(target.get("volumeMounts") or [], mount)
        volumes = self._upsert(current_volumes, volume)
        if merge:
            volumes = self._upsert(volumes, {"name": OUTPUT, "emptyDir": {"medium": "Memory"}})
        return containers, volumes, not all(before)

    def _restore_projection(self, deployment, values, baseline):
        spec = copy.deepcopy(deployment["spec"]["template"]["spec"])
        containers = spec["containers"]
        index = self._container_index(containers, baseline.get("container"))
        target = containers[index]
        original = {item["name"]: item for item in baseline.get("env") or []}
        items = []
        for item in target.get("env") or []:
            if item.get("name") in MANAGED_ENV:
                if item["name"] in original:
                    items.append(original.pop(item["name"]))
            else:
                items.append(item)
        items.extend(original.values())
        target["env"] = items
        from pxeye.services.monitoring_external import OUTPUT

        mounts = [
            m for m in target.get("volumeMounts") or [] if m.get("name") not in (VOLUME, OUTPUT)
        ]
        target["volumeMounts"] = mounts + list(baseline.get("volume_mounts") or [])
        volumes = [v for v in spec.get("volumes") or [] if v.get("name") not in (VOLUME, OUTPUT)]
        volumes += list(baseline.get("volumes") or [])
        before = deployment["spec"]["template"]["spec"]
        changed = (
            containers != before["containers"]
            or volumes != (before.get("volumes") or [])
            or ANNOTATION
            in (deployment["spec"]["template"].get("metadata", {}).get("annotations") or {})
        )
        return containers, volumes, changed

    def _snapshot(self, deployment, values):
        _, container = self._find_container(deployment, values)
        return {
            "container": container.get("name"),
            "env": [
                copy.deepcopy(i) for i in container.get("env") or [] if i.get("name") in MANAGED_ENV
            ],
            "volume_mounts": [
                copy.deepcopy(m) for m in container.get("volumeMounts") or [] if m["name"] == VOLUME
            ],
            "volumes": [
                copy.deepcopy(v)
                for v in deployment["spec"]["template"]["spec"].get("volumes") or []
                if v.get("name") == VOLUME
            ],
            "recorded_at": time.time(),
        }

    def _patch_deployment(self, values, deployment, containers, volumes, annotation, merge=None):
        body = {
            "metadata": {"resourceVersion": deployment["metadata"].get("resourceVersion")},
            "spec": {
                "template": {
                    "metadata": {"annotations": {ANNOTATION: annotation}},
                    "spec": {"containers": containers, "volumes": volumes},
                }
            },
        }
        if merge or (self.state.get("applied") or {}).get("merge"):
            from pxeye.services.monitoring_external import MERGER, merger

            spec = deployment["spec"]["template"]["spec"]
            init = [c for c in spec.get("initContainers", []) if c["name"] != MERGER]
            if merge:
                init.append(merger(merge))
            body["spec"]["template"]["spec"]["initContainers"] = init
        try:
            self.cluster.patch("deployments", values["deployment"], body, values["namespace"])
        except ClusterError as error:
            if error.code == 409:
                raise MonitoringConflict(
                    "hardware-health Deployment 在读取后被其他操作修改，未更新采集服务。请核对凭据后重试。"
                ) from None
            raise

    def _wait_ready(self, values):
        deadline = self.clock() + self.wait_seconds
        while True:
            row = self.cluster.get("deployments", values["deployment"], values["namespace"]) or {}
            status = row.get("status") or {}
            spec = row.get("spec") or {}
            replicas = spec.get("replicas", 1)
            if spec.get("paused") or replicas == 0:
                return None
            generation = (row.get("metadata") or {}).get("generation", 1)
            if (
                status.get("observedGeneration", 0) >= generation
                and status.get("updatedReplicas", 0) >= replicas
                and status.get("replicas", replicas) == replicas
                and status.get("availableReplicas", 0) >= replicas
                and not status.get("unavailableReplicas")
            ):
                return row
            if self.clock() >= deadline:
                raise TimeoutError
            self.sleep(self.poll_seconds)

    # ---- views ----------------------------------------------------------------------------
    def dashboards(self):
        directory = self.app.static / "dashboards"
        rows = []
        for file in sorted(directory.glob("*.json")) if directory.is_dir() else []:
            title = file.stem
            try:
                loaded = json.loads(file.read_text(encoding="utf-8"))
                title = str(loaded.get("title") or title)[:120]
            except (OSError, ValueError, AttributeError):
                pass
            zh = re.search(r"(^|[._-])(zh|cn)([._-]|$)", file.stem) or re.search("[一-鿿]", title)
            rows.append(
                {
                    "name": file.stem,
                    "title": title,
                    "language": "zh" if zh else "en",
                    "url": "/dashboards/" + file.name,
                }
            )
        return rows

    def _drift(self, values):
        applied = self.state.get("applied")
        if not applied or not applied.get("env_hash"):
            return {"detected": False, "reason": "尚未下发监控配置。"}
        try:
            deployment = self.cluster.get("deployments", values["deployment"], values["namespace"])
        except ClusterError as error:
            return {"detected": False, "reason": "无法读取集群，未能核对运行配置：" + str(error)}
        if deployment is None:
            return {"detected": True, "reason": "集群中找不到 hardware-health Deployment。"}
        try:
            _, container = self._find_container(deployment, values)
        except ValueError as error:
            return {"detected": True, "reason": str(error)}
        template = deployment["spec"]["template"]
        annotation = (template.get("metadata", {}).get("annotations") or {}).get(ANNOTATION)
        from pxeye.services.monitoring_external import check_runtime

        try:
            check_runtime(template["spec"], applied.get("merge"))
        except MonitoringConflict as error:
            return {"detected": True, "reason": str(error)}
        if env_hash(self._current_managed(container)) != applied["env_hash"]:
            return {"detected": True, "reason": "运行中的受管环境变量与 PXEye 下发的不一致。"}
        if self._projection(deployment, values, self._current_managed(container))[2]:
            return {"detected": True, "reason": "采集服务凭据挂载与下发记录不一致。"}
        if annotation != str(applied.get("deployed_revision")):
            return {
                "detected": True,
                "reason": "Deployment 版本注解与 PXEye 记录的下发版本不一致。",
            }
        return {"detected": False, "reason": "运行配置与 PXEye 下发的一致。"}

    @staticmethod
    def _applied_view(applied):
        if not applied:
            return None
        return {
            key: applied.get(key)
            for key in ("revision", "applied_at", "actor", "status", "message")
        }

    def _active(self):
        managed = (self.state.get("applied") or {}).get("endpoints", [])
        return managed + list(self.state.get("external_links", {}).values())

    def view(self):
        values = self.settings()
        base = {
            "enabled": values["enabled"],
            "status_poll_seconds": values["status_poll_seconds"],
            "target": self.target(),
            "revision": self.state["revision"],
            "endpoints": copy.deepcopy(self.state["endpoints"]),
            "active": copy.deepcopy(self._active()),
            "bindings": copy.deepcopy(self.state.get("bindings", {})),
            "profiles": [],
            "applied": self._applied_view(self.state.get("applied")),
            "drift": {"detected": False, "reason": ""},
            "history": [
                {
                    key: row.get(key)
                    for key in ("revision", "applied_at", "actor", "endpoint_count", "status")
                }
                for row in self.state["history"]
            ],
            "dashboards": self.dashboards(),
            "warnings": [],
        }
        for e in base["active"]:
            if e.get("external"):
                base["bindings"][e["id"]] = e.pop("binding")
                e.pop("credentials_profile", None)
        if not values["enabled"]:
            return base
        if base["active"]:
            from pxeye.services.monitoring_devices import inventory_status

            base["registered"] = inventory_status(self.app, base["active"])
        try:
            base["profiles"] = self._profile_rows(self._read_secret(values)[1])
        except (ClusterError, ValueError) as error:
            base["warnings"].append("无法读取凭据 Secret：" + str(error))
        base["drift"] = self._drift(values)
        return base

    # ---- status read-back -----------------------------------------------------------------
    def _http_get(self, url, limit=32 * 1024 * 1024):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(url), timeout=5) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("响应过大")
        return data.decode("utf-8", "replace")

    def start_sampler(self):
        def sample():
            while True:
                self.sampler_wakeup.clear()
                delay = 300
                try:
                    settings = self.settings()
                    delay = settings["status_poll_seconds"]
                    if self._active() and settings["enabled"]:
                        self.status()
                        with self.status_lock:
                            delay -= time.monotonic() - self.last_sample[1]
                    else:
                        with self.status_lock:
                            self.observations.clear()
                            self.last_sample = None
                except Exception:
                    logging.exception("Hardware monitoring status check failed")
                self.sampler_wakeup.wait(max(1, delay))

        threading.Thread(target=sample, daemon=True, name="pxeye-health-status").start()

    def status(self, *, refresh=False):
        with self.status_lock:
            now = time.monotonic()
            revision = (
                self.state["revision"],
                (self.state.get("applied") or {}).get("deployed_revision"),
            )
            if self.last_sample and not refresh:
                version, taken, result = self.last_sample
                if version == revision and now - taken < self.settings()["status_poll_seconds"]:
                    return result
            result = self._sample()
            self.last_sample = revision, now, result
            return result

    def _sample(self):
        values = self._require_enabled()
        applied = self.state.get("applied") or {}
        deployment = None
        base = "http://%s.%s.svc:%d" % (values["service"], values["namespace"], values["port"])
        ready, message = None, ""
        try:
            deployment = self.cluster.get("deployments", values["deployment"], values["namespace"])
            if deployment is None:
                message = "集群中找不到 hardware-health Deployment。"
            else:
                ready = (deployment.get("status") or {}).get("readyReplicas", 0)
        except ClusterError as error:
            message = str(error)
        metrics = telemetry = None
        reachable = True
        try:
            metrics = self._http_get(base + "/metrics")
        except (OSError, ValueError):
            reachable = False
            message = (message + " " if message else "") + "无法访问 hardware-health 的 /metrics。"
        if reachable:
            try:
                telemetry = self._http_get(base + "/telemetry")
            except (OSError, ValueError):
                message = (
                    message + " " if message else ""
                ) + "无法读取 /telemetry，未能核对采集样本。"
        if applied is not self.state.get("applied") and applied:
            raise MonitoringConflict("监控配置刚刚更新，请刷新。")
        active = self._active()
        if deployment and (applied.get("env_hash") or self.state.get("external_links")):
            from pxeye.services.monitoring_devices import guard

            try:
                guard(self, values, deployment, writing=False)
                if self.state.get("external_links"):
                    from pxeye.services.monitoring_external import match, source

                    external = source(self, values, deployment)
                    if any(not match(e, external) for e in active if e.get("external")):
                        raise MonitoringConflict("外部端点配置已变化。")
            except ValueError:
                message = "运行配置与下发记录不一致。"
                reachable = False
        rows, summary = self._classify(
            active,
            active,
            metrics,
            telemetry,
            reachable and telemetry is not None and bool(ready),
        )
        checked = time.time()
        current = {}
        for endpoint, row in zip(active, rows):
            key = (
                row["id"],
                row["ip"],
                row["mac"],
                endpoint["port"],
                endpoint["serial"],
            )
            observation = self.observations.get(key, {})
            version = applied.get("deployed_revision")
            if observation.get("revision") != version:
                observation = {"history": observation.get("history", []), "revision": version}
            self._observe(row, observation, checked)
            current[key] = observation
        self.observations = current
        if reachable and not message:
            message = summary
        return {
            "checked_at": checked,
            "health": {
                "reachable": reachable and telemetry is not None,
                "ready_replicas": ready,
                "message": message,
            },
            "endpoints": rows,
        }

    @staticmethod
    def _observe(row, obs, now):
        """Keep bounded state only. A successful scrape alone cannot date a BMC reading."""
        runs = row.pop("sensor_runs")
        previous = obs.get("runs")
        failures = row.pop("sensor_failures")
        sensed = row.pop("sensed")
        if row["state"] == "ok" and not sensed:
            row.update(state="pending", detail="已有遥测样本，等待传感器采集。")
        if row["state"] != "unknown":
            if previous is None or runs < previous or failures < obs.get("failures", 0):
                obs.update(start=now, last_good=None, last_run=None, partial=False)
            elif runs > previous:
                obs["last_run"] = now
                obs["partial"] = failures > obs["failures"]
                if row["state"] == "ok" and not obs["partial"]:
                    obs["last_good"] = now
            obs.update(runs=runs, failures=failures)
            if row["state"] in ("ok", "pending"):
                if now - (obs.get("last_run") or obs["start"]) >= 180:
                    row.update(
                        state="unknown",
                        detail="连续 3 分钟未观察到传感器采集轮次增加，请核对采集周期和服务日志。",
                    )
                elif obs.get("partial") and row["state"] == "ok":
                    row.update(
                        state="failing", detail="最近检查发现传感器读取失败，部分数据可能缺失。"
                    )
                elif row["state"] == "ok" and not obs.get("last_good"):
                    row.update(
                        state="pending", detail="已有指标样本，等待下一轮传感器采集确认数据更新。"
                    )
        history = obs.setdefault("history", [])
        # Manual refreshes and multiple viewers share a single observation per interval.
        while history and int(now // 30) <= history[-1]["at"] // 30:
            history.pop()
        history.append({"at": int(now), "state": row["state"]})
        while history and history[0]["at"] // 30 <= int(now // 30) - 30:
            history.pop(0)
        del history[:-30]
        row.update(history=copy.deepcopy(history), last_good=obs.get("last_good"))

    @staticmethod
    def _classify(draft, applied, metrics, telemetry, reachable):
        """Per-endpoint state from the service's own exposition.

        The exposition names an endpoint by ``endpoint_key`` (its MAC, lower case, or
        ``ip:<address>``), plus ``endpoint_mac`` and ``endpoint_ip`` on telemetry series
        (health crate ``sink/events.rs`` ``series_labels``).  Telemetry series exist only for
        what a collector fetched.  ``*_collector_iteration_seconds_count`` counts every run,
        including failed ones, and ``*_collector_fetch_failures_total`` counts partial
        failures, but neither is split by cause: a rejected credential, an unreachable BMC and
        a timeout look the same, so a silent endpoint is reported as ``failing`` only.
        """
        samples, iterations, failures, active = {}, {}, {}, None
        sensor_runs, sensor_failures = {}, {}
        # Telemetry keeps the last readings after a failed pass; the sensor collector's
        # ``monitored_entities`` drops to 0 when its latest pass read nothing.
        sensed = {}

        def keys(labels):
            """One identity per series, so a sample is never counted twice."""
            key = (labels.get("endpoint_key") or labels.get("endpoint_mac") or "").lower()
            if not key and labels.get("endpoint_ip"):
                key = "ip:" + labels["endpoint_ip"].lower()
            return [key] if key else []

        for _, labels, _value in parse_samples(telemetry or ""):
            for key in keys(labels):
                samples[key] = samples.get(key, 0) + 1
        for name, labels, value in parse_samples(metrics or ""):
            if name.endswith("_active_endpoints"):
                active = value
            if (
                name.endswith("_monitored_entities")
                and labels.get("collector_type") == "sensor_collector"
            ):
                for key in keys(labels):
                    sensed[key] = sensed.get(key, 0) + value
            if (
                name.endswith("_collector_iteration_seconds_count")
                and labels.get("collector_type") == "sensor_collector"
            ):
                for key in keys(labels):
                    sensor_runs[key] = sensor_runs.get(key, 0) + value
            if (
                name.endswith("_collector_fetch_failures_total")
                and labels.get("collector_type") == "sensor_collector"
            ):
                for key in keys(labels):
                    sensor_failures[key] = sensor_failures.get(key, 0) + value
            for suffix, table in (
                ("_collector_iteration_seconds_count", iterations),
                ("_collector_fetch_failures_total", failures),
            ):
                if name.endswith(suffix):
                    for key in keys(labels):
                        table[key] = table.get(key, 0) + value

        deployed = {(row["mac"], row["ip"]) for row in applied}
        rows = []
        for item in draft:
            mac = item["mac"].lower()
            keyset = (mac, "ip:" + item["ip"].lower())
            count = int(sum(samples.get(key, 0) for key in keyset))
            runs = sum(iterations.get(key, 0) for key in keyset)
            bad = int(sum(failures.get(key, 0) for key in keyset))
            stale = any(key in sensed for key in keyset) and not any(
                sensed.get(key, 0) for key in keyset
            )
            row = {"id": item["id"], "ip": item["ip"], "mac": item["mac"], "metric_samples": count}
            row["failures"] = bad
            row["sensed"] = any(sensed.get(key, 0) > 0 for key in keyset)
            row["sensor_failures"] = sum(sensor_failures.get(key, 0) for key in keyset)
            row["sensor_runs"] = sum(sensor_runs.get(key, 0) for key in keyset)
            if not reachable:
                row.update(
                    state="unknown", detail="未能确认采集服务就绪或读取指标，无法判断采集状态。"
                )
            elif (item["mac"], item["ip"]) not in deployed:
                row.update(state="pending", detail="该端点尚未下发到集群；请先预览并应用。")
            elif count > 0 and stale and row["sensor_runs"] > 0:
                detail = "最近一轮未读到传感器数据，已有 %d 个样本无法证明数据仍在更新" % count
                if bad:
                    detail += "，累计 %d 次采集失败" % bad
                detail += "。请核对设备凭据与管理网络。"
                row.update(state="failing", detail=detail)
            elif count > 0:
                detail = "已采集 %d 个样本。" % count
                if bad:
                    detail += "累计 %d 次部分采集失败（可能是个别传感器不可读）。" % bad
                row.update(state="ok", detail=detail)
            elif row["sensor_runs"] > 0 or bad > 0:
                detail = "采集器已运行 %d 次，但没有任何遥测样本" % runs
                if bad:
                    detail += "，累计 %d 次采集失败" % bad
                detail += (
                    "。服务指标不区分认证失败、网络不可达与超时；"
                    "请核对设备凭据与采集服务到控制器的网络。"
                )
                row.update(state="failing", detail=detail)
            else:
                row.update(
                    state="pending",
                    detail="采集器尚未开始首轮采集；服务刚重启时属正常，持续存在请查看 Pod 日志。",
                )
            rows.append(row)
        summary = "服务可访问"
        if active is not None:
            summary += "，活动端点 %d 个" % active
        return rows, summary + "。"

    # ---- preview / save -------------------------------------------------------------------
    def _profiles_for(self, values, extra=()):
        """Profile name → whether it carries a complete credential."""
        _, profiles = self._read_secret(values)
        known = {
            name: bool(row.get("username") and row.get("password"))
            for name, row in profiles.items()
        }
        for name in extra:
            known.setdefault(name, True)
        return known

    @staticmethod
    def _extra_profiles(body):
        names = []
        for item in body.get("profiles") or []:
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and NAME.fullmatch(name):
                names.append(name)
        return names

    def _check_profiles(self, endpoints, known, errors):
        for item in endpoints:
            profile = item["credentials_profile"]
            if not profile:
                continue
            if profile not in known:
                errors.append(
                    {
                        "id": item["id"],
                        "field": "credentials_profile",
                        "message": "缺少凭据“%s”，请在纳管设备中核对并同步。" % profile,
                    }
                )
            elif not known[profile]:
                errors.append(
                    {
                        "id": item["id"],
                        "field": "credentials_profile",
                        "message": "凭据 profile “%s”缺少用户名或密码。" % profile,
                    }
                )

    def preview(self, body):
        if set(body) - {"endpoints", "expected_revision", "profiles"}:
            raise ValueError("请求字段无效。")
        values = self._require_enabled()
        endpoints, errors = normalize_endpoints(body.get("endpoints"))
        expected = body.get("expected_revision")
        if expected is not None and expected != self.state["revision"]:
            errors.append(
                {
                    "id": "",
                    "field": "expected_revision",
                    "message": "监控配置已被更新，请刷新页面后重试。",
                }
            )
        if not endpoints:
            errors.append(
                {
                    "id": "",
                    "field": "endpoints",
                    "message": "端点为空；如需停止监控请使用“停用监控”。",
                }
            )
        try:
            known = self._profiles_for(values, self._extra_profiles(body))
            self._check_profiles(endpoints, known, errors)
        except (ClusterError, ValueError) as error:
            errors.append({"id": "", "field": "credentials_profile", "message": str(error)})
        valid = not errors
        env = managed_env(endpoints, values["mount_path"]) if valid else {}
        applied = self.state.get("applied") or {}
        old = {row["id"]: row for row in applied.get("endpoints") or []}
        new = {row["id"]: row for row in endpoints}

        def brief(row):
            return {"id": row["id"], "ip": row["ip"], "mac": row["mac"]}

        changes = {
            "added": [brief(new[k]) for k in new if k not in old],
            "removed": [brief(old[k]) for k in old if k not in new],
            "modified": [
                dict(brief(new[k]), fields=[f for f in new[k] if new[k][f] != old[k].get(f)])
                for k in new
                if k in old and new[k] != old[k]
            ],
        }
        return {
            "valid": valid,
            "errors": errors,
            "changes": changes,
            "restart_required": valid and env_hash(env) != applied.get("env_hash"),
            "managed_env": env,
        }

    def save(self, body):
        if set(body) - {"endpoints", "expected_revision"}:
            raise ValueError("请求字段无效。")
        self._require_enabled()
        with self.lock:
            self._check_revision(body.get("expected_revision"))
            endpoints, errors = normalize_endpoints(body.get("endpoints"))
            if errors:
                raise ValueError("；".join(e["message"] for e in errors[:3]))
            self.state["endpoints"] = endpoints
            self.state["revision"] += 1
            self._save()
        return self.view()

    def set_interval(self, body):
        if set(body) != {"seconds"}:
            raise ValueError("请求字段无效。")
        seconds = body.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 30 <= seconds <= 3600:
            raise ValueError("检查间隔必须是 30 到 3600 之间的整数秒。")
        with self.lock:
            self.state["status_poll_seconds"] = seconds
            self._save()
        return self.view() | {"result": {"status": "applied", "message": "状态检查间隔已保存。"}}

    # ---- credentials ----------------------------------------------------------------------
    def credentials(self, body, actor):
        if set(body) - {"name", "username", "password", "delete", "confirmation"}:
            raise ValueError("请求字段无效。")
        values = self._require_enabled()
        self._confirm(body, "credentials")
        name = body.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("profile 名称只能包含字母、数字和 . _ : -，且不超过 64 个字符。")
        with self.lock:
            from pxeye.services.monitoring_external import source

            if source(self, values, self._deployment(values)):
                raise ValueError("已有外部配置，请通过纳管设备同步 PXEye 凭据。")
            secret, profiles = self._read_secret(values)
            referenced = {row["credentials_profile"] for row in self.state["endpoints"]} | {
                row["credentials_profile"]
                for row in (self.state.get("applied") or {}).get("endpoints") or []
            }
            if body.get("delete") is True:
                if name not in profiles:
                    raise ValueError("凭据 profile 不存在。")
                if name in referenced:
                    raise ValueError("该 profile 仍被端点引用；请先修改或删除相关端点并重新下发。")
                del profiles[name]
                message = "凭据 profile 已删除。"
            else:
                username, password = body.get("username"), body.get("password")
                if not isinstance(username, str) or not USERNAME.fullmatch(username):
                    raise ValueError("用户名只能包含字母、数字和 . _ @ : + -，且不超过 64 个字符。")
                if password in (None, "") and name in profiles:
                    password = profiles[name].get("password")
                if (
                    not isinstance(password, str)
                    or not 1 <= len(password) <= 256
                    or any(ord(c) < 0x20 or ord(c) == 0x7F for c in password)
                ):
                    raise ValueError("密码长度须为 1-256 个字符，且不能含控制字符。")
                if name not in profiles and len(profiles) >= MAX_PROFILES:
                    raise ValueError("凭据 profile 最多 %d 个。" % MAX_PROFILES)
                profiles[name] = {"username": username, "password": password}
                message = "凭据已保存。"
            self._write_secret(values, secret, profiles)
        message += (
            "运行中的 hardware-health 约 60 秒内自动重新加载凭据，不会重启。"
            if name in referenced
            else "未被端点引用时不影响运行中的采集。"
        )
        return self.view() | {"result": {"status": "applied", "message": message}}

    # ---- apply / disable / rollback -------------------------------------------------------
    def _record(self, status, message, actor, entry, **fields):
        applied = dict(self.state.get("applied") or {})
        if "bindings" in fields:
            self.state["bindings"] = fields.pop("bindings")
        applied.update(
            revision=self.state["revision"],
            applied_at=time.time(),
            actor=actor,
            status=status,
            message=message,
            **fields,
        )
        self.state["applied"] = applied
        self._history(
            {
                "revision": self.state["revision"],
                "applied_at": applied["applied_at"],
                "actor": actor,
                "endpoint_count": len(entry),
                "status": status,
                "message": message,
                "endpoints": copy.deepcopy(entry),
                "bindings": dict(self.state.get("bindings", {})),
            }
        )
        self._save()

    def _apply_current(self, actor, bindings=None, deployment=None, external=None, merge=None):
        values = self._require_enabled()
        endpoints, errors = normalize_endpoints(self.state["endpoints"])
        if not endpoints and not (merge and "rack_overrides" in merge):
            raise ValueError("端点为空，无法下发；如需停止监控请使用“停用监控”。")
        secret, profiles = self._read_secret(values)
        if secret is None:
            raise ValueError("尚未创建采集凭据，请从纳管设备启用监控。")
        self._check_profiles(
            endpoints,
            {n: bool(r.get("username") and r.get("password")) for n, r in profiles.items()},
            errors,
        )
        if errors:
            raise ValueError("；".join(e["message"] for e in errors[:3]))
        env = managed_env(endpoints, values["mount_path"])
        deployment = deployment or self._deployment(values)
        from pxeye.services.monitoring_devices import guard
        from pxeye.services.monitoring_external import check_merge, combined_array, source

        guard(self, values, deployment)
        live = source(self, values, deployment)
        if live:
            if bindings is None:
                raise ValueError("已有外部端点，请从纳管设备启用监控。")
            previous_merge = self.state.get("applied", {}).get("merge") or {}
            config = check_merge(
                self,
                live,
                endpoints,
                profiles,
                previous_merge.get("rack_overrides", {}),
            )
            if external and (external != live or config != merge):
                raise MonitoringConflict("已有配置已变化，请重新预览。")
            merge = config
            env[ENV_ENDPOINTS] = combined_array(
                live, endpoints, (merge or {}).get("rack_overrides", {})
            )
        if not (self.state.get("applied") or {}).get("env_hash"):
            self.state["baseline"] = self._snapshot(deployment, values)
            self._save()
        containers, volumes, changed = self._projection(deployment, values, env, merge)
        revision = self.state["revision"]
        previous = self.state.get("applied") or {}
        fields = {
            "merge": merge,
            "bindings": bindings or {},
            "env_hash": env_hash(env),
            "endpoints": copy.deepcopy(endpoints),
        }
        if not changed:
            self._record(
                "applied",
                "端点与受管环境变量未变化，Deployment 未修改、未重启；凭据变更将在采集服务重新加载后生效。",
                actor,
                endpoints,
                deployed_revision=previous.get("deployed_revision", revision),
                **fields,
            )
            return {
                "status": "applied",
                "restarted": False,
                "message": self.state["applied"]["message"],
            }
        try:
            self._patch_deployment(values, deployment, containers, volumes, str(revision), merge)
        except (ClusterError, MonitoringConflict) as error:
            self._record("failed", "下发失败：" + str(error), actor, endpoints)
            raise
        try:
            ready = self._wait_ready(values)
            if ready is None:
                message = "配置已写入。采集服务暂停更新或副本数为零，恢复后请核对采集状态。"
                self._record(
                    "needs_attention",
                    message,
                    actor,
                    endpoints,
                    deployed_revision=revision,
                    **fields,
                )
                return {"status": "needs_attention", "restarted": False, "message": message}
        except TimeoutError:
            message = "配置已写入但 hardware-health 未在 %d 秒内就绪；请查看 Pod 事件与日志。" % (
                self.wait_seconds
            )
            self._record(
                "needs_attention", message, actor, endpoints, deployed_revision=revision, **fields
            )
            raise ValueError(message) from None
        except ClusterError as error:
            message = "配置已写入，但读取采集服务状态失败：" + str(error)
            self._record(
                "needs_attention", message, actor, endpoints, deployed_revision=revision, **fields
            )
            raise ValueError(message) from None
        self._record(
            "applied",
            "已下发 %d 个端点，采集服务已就绪。" % len(endpoints),
            actor,
            endpoints,
            deployed_revision=revision,
            **fields,
        )
        return {"status": "applied", "restarted": True, "message": self.state["applied"]["message"]}

    def apply(self, body, actor):
        if set(body) - {"expected_revision", "confirmation"}:
            raise ValueError("请求字段无效。")
        self._require_enabled()
        self._confirm(body, "apply")
        with self.lock:
            self._check_revision(body.get("expected_revision"))
            result = self._apply_current(actor)
        return self.view() | {"result": result}

    def disable(self, body, actor):
        if set(body) - {"expected_revision", "confirmation"}:
            raise ValueError("请求字段无效。")
        values = self._require_enabled()
        self._confirm(body, "disable")
        with self.lock:
            self._check_revision(body.get("expected_revision"))
            baseline = self.state.get("baseline")
            if baseline is None or not (self.state.get("applied") or {}).get("env_hash"):
                raise ValueError("尚未下发过监控配置，无需停用。")
            deployment = self._deployment(values)
            from pxeye.services.monitoring_devices import guard

            guard(self, values, deployment)
            if (self.state.get("applied") or {}).get("merge"):
                from pxeye.services.monitoring_external import source

                source(self, values, deployment)
            containers, volumes, changed = self._restore_projection(deployment, values, baseline)
            warning = ""
            restarted = False
            if changed:
                self._patch_deployment(values, deployment, containers, volumes, None)
                try:
                    restarted = self._wait_ready(values) is not None
                    if not restarted:
                        warning = "已恢复原配置，采集服务尚未运行或已暂停更新。"
                except (TimeoutError, ClusterError):
                    warning = "已恢复原配置，但未确认采集服务就绪，请检查 Pod 状态。"
            self.state["revision"] += 1
            self.state["applied"] = None
            self.state["baseline"] = None
            self.state["bindings"] = {}
            self.state["endpoints"] = []
            self._history(
                {
                    "revision": self.state["revision"],
                    "applied_at": time.time(),
                    "actor": actor,
                    "endpoint_count": 0,
                    "status": "needs_attention" if warning else "disabled",
                    "message": warning or "已停用监控并恢复 Deployment 原有配置。",
                    "endpoints": [],
                }
            )
            self._save()
        return self.view() | {
            "result": {
                "status": "needs_attention" if warning else "disabled",
                "restarted": restarted,
                "message": warning or "已停用监控并恢复 Deployment 原有配置。",
            }
        }

    def rollback(self, body, actor):
        if set(body) - {"revision", "expected_revision", "confirmation"}:
            raise ValueError("请求字段无效。")
        self._require_enabled()
        self._confirm(body, "rollback")
        target = body.get("revision")
        with self.lock:
            self._check_revision(body.get("expected_revision"))
            row = next(
                (
                    h
                    for h in reversed(self.state["history"])
                    if h.get("revision") == target
                    and h.get("status") == "applied"
                    and h.get("endpoints")
                ),
                None,
            )
            if isinstance(target, bool) or row is None:
                raise ValueError("历史中没有该版本的成功下发记录。")
            endpoints, errors = normalize_endpoints(row["endpoints"])
            if errors:
                raise ValueError("历史记录中的端点已不满足当前校验规则。")
            if any(e["id"] in self.state.get("external_links", {}) for e in endpoints):
                raise MonitoringConflict("历史记录包含已关联的外部端点，不能回滚。")
            previous = self.state["endpoints"]
            self.state["endpoints"] = endpoints
            self.state["revision"] += 1
            try:
                result = self._apply_current(actor, row.get("bindings"))
            except Exception:
                self.state["endpoints"] = (self.state.get("applied") or {}).get(
                    "endpoints", previous
                )
                self._save()
                raise
        return self.view() | {"result": result}

    def command(self, action, body, actor):
        if action in ("device-preview", "device-apply"):
            from pxeye.services.monitoring_devices import selection

            with self.lock:
                return selection(self, body, actor, action == "device-apply")
        handlers = {
            "preview": lambda: self.preview(body),
            "save": lambda: self.save(body),
            "set-interval": lambda: self.set_interval(body),
            "credentials": lambda: self.credentials(body, actor),
            "apply": lambda: self.apply(body, actor),
            "disable": lambda: self.disable(body, actor),
            "rollback": lambda: self.rollback(body, actor),
        }
        if action not in handlers:
            raise ValueError("接口不存在。")
        return handlers[action]()
