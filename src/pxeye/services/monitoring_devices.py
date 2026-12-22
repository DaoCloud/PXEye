"""Resolve device selections on the server. No secret is accepted from the browser."""

import hashlib
import hmac
import json

from pxeye.common import digest
from pxeye.services.monitoring_external import check_merge, check_runtime, match, source
from pxeye.services.registration import registrations, secret_path
from pxeye.services.monitoring import (
    ANNOTATION,
    MAX_ENDPOINTS,
    USERNAME,
    MonitoringConflict,
    normalize_endpoints,
    managed_env,
)

TYPES = {"switch": "switch_bmc", "power_shelf": "power_shelf"}


def endpoint_id(key):
    return "device-" + digest(key)[:32]


def inventory_status(app, endpoints):
    active = {e["id"] for e in endpoints}
    result = {}
    with app.store.db() as db:
        for record in registrations(db):
            ident = endpoint_id("registration-" + record["record_id"])
            if ident in active:
                result[ident] = {
                    k: record.get(k, "")
                    for k in ("revision", "bmc_ip", "bmc_mac", "rack_id", "serial")
                }
        for row in db.execute("SELECT id,data FROM equipment_records WHERE bucket='plans'"):
            ident = endpoint_id(row["id"])
            if ident in active:
                plan = json.loads(row["data"])
                decl = plan["declaration"]
                result[ident] = dict(
                    revision=digest(plan),
                    serial=plan["serial"],
                    bmc_ip=decl.get("bmc_ip_address"),
                    bmc_mac=decl.get("bmc_mac_address"),
                    rack_id=decl.get("rack_id"),
                )
    return result


def device_sources(app, keys):
    """Use the registered controller or the original equipment declaration, never an arbitrary IP."""
    result = {}
    with app.store.db() as db:
        for record in registrations(db):
            key = "registration-" + record["record_id"]
            if key not in keys or record["kind"] not in TYPES:
                continue
            credential = {}
            if record.get("secret"):
                try:
                    credential = json.loads(secret_path(app.adapter, record["secret"]).read_text())
                except (OSError, ValueError):
                    pass
            result[key] = (
                record,
                {k: credential.get(k) for k in ("username", "password")}
                if isinstance(credential, dict)
                else {},
            )
    if keys - result.keys() and app.equipment:
        for item in app.equipment.snapshot()["items"]:
            key = item["id"]
            if key not in keys or item["kind"] not in TYPES or item.get("address_only"):
                continue
            decl = item["declaration"]
            mac = decl.get("bmc_mac_address", "").lower()
            observed = {
                ip
                for p in item["ports"]
                if p.get("mac_address") == mac
                for obs in p.get("observed") or []
                for ip in obs.get("addresses", [])
            }
            ip = decl.get("bmc_ip_address", "")
            if observed and observed != {ip}:
                ip = ""
            result[key] = (
                dict(item, bmc_ip=ip, bmc_mac=mac),
                {"username": decl.get("bmc_username"), "password": decl.get("bmc_password")},
            )
    return result


def guard(service, values, deployment, *, writing=True):
    """Never adopt an external static source or overwrite a changed projection."""
    _, container = service._find_container(deployment, values)
    env = service._current_managed(container)
    template = deployment["spec"]["template"]
    revision = (template.get("metadata", {}).get("annotations") or {}).get(ANNOTATION)
    applied = service.state.get("applied") or {}
    check_runtime(template["spec"], applied.get("merge"))
    snapshot = service._snapshot(deployment, values)
    if len(env) != len(snapshot["env"]):
        raise MonitoringConflict("采集环境变量重复，无法确认实际配置。")
    if applied.get("merge") and not service.state.get("baseline"):
        raise MonitoringConflict("原始配置快照缺失，未修改运行配置。")
    if applied.get("env_hash"):
        from pxeye.services.monitoring import env_hash

        if env_hash(env) != applied["env_hash"] or revision != str(applied["deployed_revision"]):
            raise MonitoringConflict("运行配置已被外部修改，请核对后再操作。")
        if service._projection(deployment, values, env)[2]:
            raise MonitoringConflict("凭据挂载已变化，请先核对运行配置。")
    else:
        if writing and any(
            env.get(name) in ("true", "<valueFrom>")
            for name, value in managed_env([], values["mount_path"]).items()
            if value == "false"
        ):
            raise ValueError("已显式启用其他采集来源、上报或采集器，请先核对依赖。")
        if (
            revision
            or snapshot["volumes"]
            or snapshot["volume_mounts"]
            or any(
                m.get("mountPath") == values["mount_path"]
                for m in container.get("volumeMounts") or []
            )
        ):
            raise ValueError("检测到已有监控配置，未接管或覆盖。请先核对配置来源。")


def update_notice(spec):
    """The operator owns rollout policy. PXEye never changes it to enable monitoring."""
    if spec.get("paused") or spec.get("replicas", 1) == 0:
        return "采集服务已暂停更新或副本数为零。配置可保存，恢复服务后才能确认生效。"
    if (spec.get("strategy") or {}).get("type") == "Recreate":
        return "采集服务采用 Recreate 策略。重建期间所有端点暂停采集，新采集 Pod 就绪后恢复。"
    return "更新采集服务期间，已有端点的采集可能短暂中断。"


def selection(service, body, actor, commit):
    allowed = {"devices", "mode", "expected_revision"}
    if commit:
        allowed.update(("confirmation", "token"))
    if set(body) - allowed:
        raise ValueError("请求字段无效。")
    values = service._require_enabled()
    service._check_revision(body.get("expected_revision"))
    keys = body.get("devices")
    mode = body.get("mode")
    if (
        mode not in ("enable", "disable")
        or not isinstance(keys, list)
        or not 1 <= len(keys) <= MAX_ENDPOINTS
        or not all(isinstance(k, str) and k for k in keys)
        or len(set(keys)) != len(keys)
    ):
        raise ValueError("请选择有效且不重复的监控设备。")
    applied = service.state.get("applied") or {}
    current = {e["id"]: e for e in applied.get("endpoints", [])}
    desired = dict(current)
    bindings = dict(service.state.get("bindings", {}))
    sources = device_sources(service.app, set(keys)) if mode == "enable" else {}
    changes, updates = [], {}
    for key in keys:
        ident = endpoint_id(key)
        previous = current.get(ident)
        if mode == "disable":
            if not previous:
                raise ValueError("所选设备未启用监控，请刷新设备列表。")
            changes.append(dict(id=key, serial=previous["serial"], ip=previous["ip"], problem=""))
            del desired[ident]
            bindings.pop(ident, None)
            continue
        if key not in sources:
            raise ValueError("设备已变化或类型不支持，请刷新设备列表。")
        item, credential = sources[key]
        bindings[ident] = item.get("revision") or item.get("native_revision", "")
        ip = item["bmc_ip"]
        mac = item.get("bmc_mac", "")
        serial = item.get("serial", "")
        missing = [
            label
            for value, label in (
                (ip, "控制器地址"),
                (mac, "控制器 MAC"),
                (serial, "序列号"),
                (credential.get("username") and credential.get("password"), "控制器凭据"),
            )
            if not value
        ]
        problem = "请核对" + "、".join(missing) if missing else ""
        if not problem and (
            not isinstance(credential["username"], str)
            or not isinstance(credential["password"], str)
            or not USERNAME.fullmatch(credential["username"])
            or len(credential["password"]) > 256
            or any(ord(c) < 32 or ord(c) == 127 for c in credential["password"])
        ):
            problem = "凭据格式不符合采集服务要求"
        profile = "device-" + digest([key, ip, mac, serial])[:32]
        endpoint = dict(
            id=ident,
            ip=ip,
            mac=mac,
            kind=TYPES[item["kind"]],
            port=443,
            serial=serial,
            rack_id=item.get("rack_id") or "",
            credentials_profile=profile,
        )
        changes.append(dict(id=key, serial=serial, ip=ip, problem=problem, sync=bool(previous)))
        desired[ident] = endpoint
        updates[profile] = credential
    endpoints, errors = normalize_endpoints(list(desired.values())) if desired else ([], [])
    for error in errors:
        invalid = next((r for r in changes if endpoint_id(r["id"]) == error["id"]), None)
        if invalid is None:
            raise ValueError(error["message"])
        if not invalid["problem"]:
            invalid["problem"] = error["message"]
    result = dict(
        rows=changes,
        retained=len(current.keys() - {endpoint_id(k) for k in keys}),
        first=not applied.get("env_hash"),
        restore=not endpoints,
    )
    if any(r["problem"] for r in changes):
        if commit:
            raise ValueError("设备资料不完整，请重新检查。")
        return result
    deployment = service._deployment(values)
    guard(service, values, deployment, writing=False)
    external = source(service, values, deployment)
    links = dict(service.state.get("external_links", {}))
    if mode == "enable" and links and any(not match(link, external) for link in links.values()):
        raise MonitoringConflict("已关联的外部监控端点发生变化，请先核对原配置。")
    if external:
        result["retained"] += len(external["endpoints"])
    by_id = {e["id"]: e for e in endpoints}
    for change in changes:
        ident = endpoint_id(change["id"])
        if mode != "enable":
            continue
        endpoint = by_id[ident]
        if external and endpoint["ip"] in external["endpoints"]:
            existing = match(endpoint, external)
            credential = updates[endpoint["credentials_profile"]]
            if (
                ident in current
                or not existing
                or external["profiles"][existing["credentials_profile"]] != credential
            ):
                raise ValueError("地址已在外部监控中使用，设备信息或凭据不一致，未修改任何端点。")
            if any(k != ident and v["ip"] == endpoint["ip"] for k, v in links.items()):
                raise ValueError("该外部端点已关联其他设备。")
            links[ident] = dict(existing, id=ident, external=True, binding=bindings.pop(ident))
            change["external"] = True
            result["retained"] -= 1
            del updates[endpoint["credentials_profile"]]
            del by_id[ident]
        elif ident in links:
            raise ValueError("外部端点已变化，不能将其转为 PXEye 管理。")
    endpoints = list(by_id.values())
    local_only = all(row.get("external") for row in changes)
    if not local_only:
        if not external and not applied.get("env_hash"):
            guard(service, values, deployment)
        result["update_notice"] = update_notice(deployment["spec"])
    result.update(
        local_only=local_only, coexist=bool(external), restore=not endpoints and not local_only
    )
    secret, profiles = (None, {}) if local_only else service._read_secret(values)
    metadata = (secret or {}).get("metadata", {})
    if secret and (metadata.get("labels") or {}).get("app.kubernetes.io/managed-by") != "pxeye":
        raise ValueError("已有同名外部凭据，未覆盖。")
    # Keep profiles used by live pods and recoverable revisions. Older generated
    # credentials expire as history rolls over. Leave operator profiles intact.
    retained_profiles = {e["credentials_profile"] for e in current.values()}
    for entry in service.state["history"]:
        if entry.get("status") == "applied":
            retained_profiles.update(e["credentials_profile"] for e in entry["endpoints"])
    generated = set(service.state.get("generated_profiles", []))
    if (updates.keys() & profiles.keys()) - generated:
        raise ValueError("设备凭据名称与已有配置冲突，未覆盖。")
    merged = {
        name: data
        for name, data in profiles.items()
        if name in retained_profiles or name not in generated
    }
    merged.update(updates)
    merge = None
    if endpoints and not local_only:
        merge = check_merge(service, external, endpoints, merged)
    if not local_only and any(
        not (
            merged.get(e["credentials_profile"], {}).get("username")
            and merged[e["credentials_profile"]].get("password")
        )
        for e in endpoints
    ):
        raise ValueError("保留设备的凭据不完整，请一并选择并同步。")
    if len(json.dumps({"profiles": merged}, ensure_ascii=False).encode()) > 1000000:
        raise ValueError("采集凭据超过 Secret 容量，请核对历史配置。")
    token = hmac.new(
        service.preview_key,
        json.dumps(
            [
                body["expected_revision"],
                mode,
                keys,
                bindings,
                endpoints,
                updates,
                links,
                merge,
                external and external["version"],
                result.get("update_notice"),
                deployment["spec"]["template"],
                metadata.get("resourceVersion"),
            ],
            sort_keys=True,
        ).encode(),
        hashlib.sha256,
    ).hexdigest()
    if not commit:
        return result | {"token": token}
    service._confirm(body, mode)
    supplied = body.get("token")
    if (
        not isinstance(supplied, str)
        or not supplied.isascii()
        or not hmac.compare_digest(supplied, token)
    ):
        raise MonitoringConflict("设备或集群配置已变化，请重新预览。")
    if local_only:
        service.state["external_links"] = links
        service.state["revision"] += 1
        service._save()
        return {
            "result": dict(
                status="applied",
                restarted=False,
                message="关联成功，已加入硬件监控列表，原配置和凭据未变。",
            )
        }
    if endpoints and profiles != merged:
        service._write_secret(values, secret, merged)
        service.state["generated_profiles"] = sorted((generated & merged.keys()) | updates.keys())
        service._save()
    old = service.state["endpoints"]
    service.state["endpoints"] = endpoints
    try:
        if not endpoints:
            return service.disable(
                {"confirmation": "disable", "expected_revision": service.state["revision"]}, actor
            )
        service.state["revision"] += 1
        result = service._apply_current(actor, bindings, deployment, external, merge)
        if links != service.state.get("external_links", {}):
            service.state["external_links"] = links
            service._save()
            result["message"] += " 已匹配的外部端点已加入列表。"
        return {"result": result}
    except Exception:
        service.state["endpoints"] = (service.state.get("applied") or {}).get("endpoints", old)
        service._save()
        raise
