"""Read existing health sources without taking ownership of their endpoints or Secret."""

import base64
import json
import re
import tomllib
from pathlib import PurePosixPath

from pxeye.services.monitoring import (
    CREDENTIALS_KEY,
    ENV_CREDENTIALS,
    ENV_ENDPOINTS,
    FIXED_ENV,
    K8S_NAME,
    MAX_ENDPOINTS,
    PREFIX,
    VOLUME,
    MonitoringConflict,
    normalize_endpoints,
    render_endpoints,
)
from pxeye.services.monitoring_merge import profiles

MERGER = "pxeye-monitoring-merge"
OUTPUT = "pxeye-monitoring-runtime"


def parse(raw):
    try:
        doc = tomllib.loads("items=" + raw.strip())
        entries = doc["items"]
        if (
            doc.keys() != {"items"}
            or not isinstance(entries, list)
            or not entries
            or not raw.strip().endswith("]")
        ):
            raise ValueError
        rows = []
        for item in entries:
            kind = "switch" if "switch" in item else "power_shelf"
            detail = item[kind]
            if (
                set(item) - {"ip", "port", "mac", "rack_id", "credentials_profile", kind}
                or not isinstance(detail, dict)
                or detail
                != (
                    {"serial": detail["serial"], "endpoint_role": "bmc"}
                    if kind == "switch"
                    else {"serial": detail["serial"]}
                )
            ):
                raise ValueError
            rows.append(
                dict(item, serial=detail["serial"], kind="switch_bmc" if kind == "switch" else kind)
            )
        endpoints, errors = normalize_endpoints(rows)
        if errors or len({e["ip"] for e in endpoints}) != len(entries):
            raise ValueError
        for item, endpoint in zip(rows, endpoints):
            if any(
                item.get(field, "") != endpoint[field]
                for field in ("serial", "rack_id", "credentials_profile")
            ):
                raise ValueError
        return {item["ip"]: item for item in endpoints}
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ValueError("无法安全识别已有静态端点，已停止操作。") from None


def source(service, values, deployment):
    _, container = service._find_container(deployment, values)
    baseline = (
        service.state.get("baseline")
        if (service.state.get("applied") or {}).get("env_hash")
        else None
    )
    env = service._current_managed(baseline or container)
    if any(
        i["name"].startswith(
            ("NICO_HEALTH__ENDPOINT_SOURCES__STATIC_", "CARBIDE_HEALTH__ENDPOINT_SOURCES__STATIC_")
        )
        and i["name"] not in (ENV_ENDPOINTS, ENV_CREDENTIALS)
        for i in container.get("env", [])
    ):
        raise ValueError("存在其他静态来源，无法安全合并。")
    if (service.state.get("applied") or {}).get("merge") and ENV_ENDPOINTS not in env:
        raise MonitoringConflict("外部端点快照缺失，已停止操作。")
    if ENV_ENDPOINTS not in env and ENV_CREDENTIALS not in env:
        return None
    raw = env.get(ENV_ENDPOINTS, "")
    endpoints = parse(raw)
    path = PurePosixPath(env.get(ENV_CREDENTIALS, ""))
    mounts = [m for m in container.get("volumeMounts", []) if m["mountPath"] == str(path.parent)]
    spec = deployment["spec"]["template"]["spec"]
    if (
        path.name != CREDENTIALS_KEY
        or not path.is_absolute()
        or len(mounts) != 1
        or "subPath" in mounts[0]
        or "subPathExpr" in mounts[0]
    ):
        raise ValueError("已有凭据文件未直接挂载，无法安全合并。")
    volume = next((v for v in spec["volumes"] if v["name"] == mounts[0]["name"]), {})
    ref = volume.get("secret", {})
    name = ref.get("secretName", "")
    if (
        not K8S_NAME.fullmatch(name)
        or name == values["secret"]
        or ref.get("items")
        or volume.get("name") in (VOLUME, OUTPUT)
    ):
        raise ValueError("无法隔离原有凭据和 PXEye 凭据，已停止操作。")
    config = (service.state.get("applied") or {}).get("merge")
    if config and (config["mount"] != volume["name"] or config["secret"] != name):
        raise MonitoringConflict("原凭据挂载发生变化，未下发。")
    secret = service.cluster.get("secrets", name, values["namespace"]) or {}
    try:
        original = profiles(base64.b64decode(secret["data"][CREDENTIALS_KEY], validate=True))
        required = sorted({e["credentials_profile"] for e in endpoints.values()})
        if not set(required) <= original.keys():
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError("已有凭据格式不支持或引用不完整，未修改配置。") from None
    return dict(
        raw=raw,
        endpoints=endpoints,
        profiles=original,
        required=required,
        version=secret["metadata"]["resourceVersion"],
        env=env,
        mount=mounts[0]["name"],
        secret=name,
    )


def combined_array(external, endpoints):
    head = external["raw"].strip()[:-1].rstrip()
    tail = render_endpoints(endpoints)[1:]
    combined = head + ("" if head.endswith(",") else ",") + tail
    # Reject ambiguous comments, delimiters or substitutions before writing either resource.
    if "$(" in combined or len(combined.encode()) >= 128000:
        raise ValueError("合并后的端点配置无法安全下发。")
    parsed = parse(combined)
    if len(parsed) != len(external["endpoints"]) + len(endpoints) or any(
        parsed.get(ip) != endpoint for ip, endpoint in external["endpoints"].items()
    ):
        raise ValueError("合并端点校验失败。")
    return combined


def check_merge(service, deployment, external, endpoints, managed):
    if not external:
        return None
    original = external["endpoints"]
    if len(original) + len(endpoints) > MAX_ENDPOINTS or any(
        e["ip"] in original
        or any(
            e["mac"] == o["mac"] or (e["kind"], e["serial"]) == (o["kind"], o["serial"])
            for o in original.values()
        )
        for e in endpoints
    ):
        raise ValueError("端点数量超限或设备与已有监控端点冲突，未下发。")
    if managed.keys() & external["profiles"].keys():
        raise ValueError("凭据名称与外部配置冲突，未下发。")
    if any(external["env"].get(PREFIX + k) != v for k, v in FIXED_ENV):
        raise ValueError("已有采集开关与 PXEye 不一致，无法在保持原配置的同时新增端点。")
    combined_array(external, endpoints)
    try:
        profiles(json.dumps({"profiles": managed}))
    except ValueError:
        raise ValueError("PXEye 凭据格式无法安全合并。") from None
    strategy = deployment["spec"].get("strategy", {})
    rolling = strategy.get("rollingUpdate") or {}
    unavailable = rolling.get("maxUnavailable", "25%")
    replicas = deployment["spec"].get("replicas", 1)
    if (
        strategy.get("type", "RollingUpdate") != "RollingUpdate"
        or not replicas
        or rolling.get("maxSurge") in (0, "0%")
        or not (unavailable in (0, "0%") or (unavailable == "25%" and replicas < 4))
    ):
        raise ValueError("采集服务的更新策略不能保证新副本就绪前保留原副本，已停止下发。")
    previous = (service.state.get("applied") or {}).get("merge")
    if previous:
        return previous
    site = service.app.config.get("site") or {}
    name = site.get("deployment", "")
    if not K8S_NAME.fullmatch(name):
        raise ValueError("无法确认 PXEye 部署名称。")
    console = service.cluster.get("deployments", name, service.cluster.namespace) or {}
    containers = console.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    image = next((c["image"] for c in containers if c["name"] == "pxeye"), "")
    if not re.fullmatch(r".+@sha256:[a-f0-9]{64}", image):
        raise ValueError("混合监控需要使用按摘要固定的 PXEye 镜像。")
    return dict(
        image=image,
        mount=external["mount"],
        secret=external["secret"],
        required=external["required"],
    )


def merger(config):
    return dict(
        name=MERGER,
        image=config["image"],
        restartPolicy="Always",
        command=["/opt/pxeye/bin/python", "-B", "-m", "pxeye.services.monitoring_merge"],
        env=[dict(name="EXTERNAL_PROFILES", value=json.dumps(config["required"]))],
        volumeMounts=[
            dict(name=config["mount"], mountPath="/original", readOnly=True),
            dict(name=VOLUME, mountPath="/managed", readOnly=True),
            dict(name=OUTPUT, mountPath="/merged"),
        ],
        securityContext=dict(
            runAsNonRoot=True,
            runAsUser=1000,
            allowPrivilegeEscalation=False,
            readOnlyRootFilesystem=True,
            capabilities={"drop": ["ALL"]},
        ),
        startupProbe={
            "exec": {"command": ["/usr/bin/test", "-s", "/merged/credentials.json"]},
            "periodSeconds": 2,
            "failureThreshold": 30,
        },
    )


def check_runtime(spec, config):
    sidecars = [c for c in spec.get("initContainers", []) if c["name"] == MERGER]
    outputs = [v for v in spec.get("volumes", []) if v["name"] == OUTPUT]
    if not config:
        if (
            sidecars
            or outputs
            or any(
                c["name"] == MERGER or any(m["name"] == OUTPUT for m in c.get("volumeMounts", []))
                for c in spec["containers"]
            )
        ):
            raise MonitoringConflict("已有同名凭据合并容器或卷，未覆盖。")
        return
    expected = merger(config)
    if (
        len(sidecars) != 1
        or len(outputs) != 1
        or outputs[0].get("emptyDir", {}).get("medium") != "Memory"
        or any(
            sidecars[0].get(k) != expected[k]
            for k in ("image", "command", "restartPolicy", "env", "volumeMounts")
        )
        or not any(
            v["name"] == config["mount"]
            and v.get("secret", {}).get("secretName") == config["secret"]
            for v in spec.get("volumes", [])
        )
    ):
        raise MonitoringConflict("凭据合并容器或原有挂载已变化，请先核对。")


def match(endpoint, external):
    if not external:
        return None
    other = external["endpoints"].get(endpoint["ip"])
    if other and all(endpoint[k] == other[k] for k in ("mac", "serial", "kind", "port", "rack_id")):
        return other
    return None
