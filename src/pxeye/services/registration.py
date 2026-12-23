"""Local equipment facts. Only a separate planning action can create executable intent."""

import base64
import hmac
import ipaddress
import json
import re
import secrets
import time
import uuid

from pxeye.common import atomic_json
from pxeye.domain.workbook import interface_workbook, workbook_rows

FIELDS = ("kind", "serial", "bmc_ip", "management_ip", "rack_id", "username", "password")
LEGACY = (
    "设备类型*",
    "序列号",
    "BMC / PMC 地址*",
    "管理地址",
    "机柜",
    "控制器账号",
    "控制器密码",
)
HEADERS = (*LEGACY[:3], "BMC / PMC MAC", *LEGACY[3:])
KINDS = {"计算服务器": "server", "NVSwitch": "switch", "电源框": "power_shelf", "DPU": "dpu"}


def template():
    return base64.b64decode(interface_workbook(HEADERS, [], registration=True))


def normalize(values):
    if not isinstance(values, dict) or set(values) - set(FIELDS) - {"bmc_mac"}:
        raise ValueError("设备登记字段无效。")
    row = {}
    for key in (*FIELDS, "bmc_mac"):
        value = values.get(key, "")
        if not isinstance(value, str) or len(value) > 128 or any(ord(c) < 32 for c in value):
            raise ValueError("字段过长或包含控制字符。")
        row[key] = value if key == "password" else value.strip()
    row["kind"] = KINDS.get(row["kind"], row["kind"].lower())
    row["bmc_mac"] = row["bmc_mac"].lower().replace("-", ":")
    if row["bmc_mac"] and (
        not re.fullmatch(r"(?:[a-f0-9]{2}:){5}[a-f0-9]{2}", row["bmc_mac"])
        or row["bmc_mac"] in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff")
    ):
        raise ValueError("控制器 MAC 格式无效。")
    if row["kind"] not in KINDS.values():
        raise ValueError("设备类型请填写计算服务器、NVSwitch、电源框或 DPU。")
    if row["serial"] and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", row["serial"]):
        raise ValueError("序列号只能包含字母、数字、点、下划线和短横线。")
    if row["management_ip"] and row["kind"] != "server":
        raise ValueError("仅计算服务器可填写主机管理地址。")
    for key, label in (("bmc_ip", "BMC / PMC 地址"), ("management_ip", "管理地址")):
        if key == "management_ip" and not row[key]:
            continue
        try:
            ip = ipaddress.IPv4Address(row[key])
        except ValueError:
            raise ValueError(label + "必须是有效的 IPv4 地址。") from None
        if ip.is_multicast or ip.is_unspecified or ip.is_loopback or int(ip) == 0xFFFFFFFF:
            raise ValueError(label + "不可用。")
    if bool(row["username"]) != bool(row["password"]):
        raise ValueError("控制器账号和密码请同时填写或同时留空。")
    return row


def registrations(db):
    return [
        dict(json.loads(r["data"]), record_id=r["id"])
        for r in db.execute(
            "SELECT id,data FROM equipment_records WHERE bucket='registration' ORDER BY id"
        )
    ]


def public(row):
    return {
        k: row[k] for k in ("kind", "serial", "bmc_ip", "management_ip", "rack_id", "revision")
    } | {
        "credential_present": bool(row.get("secret")),
        "bmc_mac": row.get("bmc_mac", ""),
    }


def include_registrations(store, items):
    # Join only for display. Never feed unverified addresses into DHCP or discovery.
    existing = {(i["kind"], i["serial"].casefold()): i for i in items if i.get("serial")}
    with store.db() as db:
        rows = registrations(db)
    for row in rows:
        key = row["serial"].casefold()
        item = existing.get((row["kind"], key))
        if item is None:
            item = registration_item(row)
            items.append(item)
        item["registration"] = public(row)


def registration_item(row):
    from pxeye.services.monitoring_devices import endpoint_id

    key = "registration-" + row["record_id"]
    item = dict(
        id=key,
        ports=[],
        status="registered",
        kind=row["kind"],
        serial=row["serial"],
        rack_id=row["rack_id"],
        name="" if row["serial"] else row["bmc_ip"],
        declaration={},
        registration=public(row),
    )
    if row["kind"] in ("switch", "power_shelf"):
        item["monitoring_id"] = endpoint_id(key)
    return item


def secret_path(adapter, ref):
    return adapter.data / "config" / "registration-credentials" / (uuid.UUID(ref).hex + ".json")


def registration_by_revision(db, revision):
    if not isinstance(revision, str) or not revision:
        raise ValueError("登记版本无效。")
    return next((r for r in registrations(db) if r["revision"] == revision), {})


def read_serial(equipment, body):
    """Explicit, single-controller lookup. Neither save nor import invokes this."""
    from pxeye.services.device_identity import read_registration_identity

    row = normalize(body.get("device"))
    credential = {k: row[k] for k in ("username", "password")}
    if not credential["password"]:
        with equipment.store.db() as db:
            old = registration_by_revision(db, body["revision"]) if body.get("revision") else {}
        if not old.get("secret") or (old["bmc_ip"], old["kind"]) != (row["bmc_ip"], row["kind"]):
            raise ValueError("请填写当前控制器的账号和密码。")
        credential = json.loads(secret_path(equipment.adapter, old["secret"]).read_text())
    try:
        identity = read_registration_identity(equipment.adapter, row["bmc_ip"], credential)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, AttributeError):
        raise ValueError("无法读取唯一序列号，请核对控制器地址和凭据，或手动填写。") from None
    if identity["kind"] != row["kind"]:
        raise ValueError("控制器返回的设备类型与所选类型不一致。")
    if row["serial"] and row["serial"] != identity["serial"]:
        raise ValueError("控制器返回的序列号与填写值不一致，请核对。")
    result = {"serial": normalize(dict(row, serial=identity["serial"]))["serial"]}
    if row["kind"] in ("switch", "power_shelf"):
        interfaces = identity.get("manager_interfaces", [])
        matches = [nic for nic in interfaces if row["bmc_ip"] in nic["ips"]]
        result["interfaces"] = interfaces
        result["macs"] = sorted({nic["mac"] for nic in interfaces})
        result["matched_mac"] = matches[0]["mac"] if len(matches) == 1 else ""
    return result


def start_plan(db, adapter, body, http):
    """Only an explicit system configuration save may use a registration credential."""
    body = dict(body)
    revision = body.pop("registration_revision")
    machine = body.get("machine")
    if not isinstance(machine, dict) or body.get("id") or body.get("revision"):
        raise ValueError("请重新打开系统配置。")
    serial = machine.get("chassis_serial_number")
    if not isinstance(serial, str) or not serial:
        raise ValueError("请先在地址管理中补充设备序列号。")
    row = registration_by_revision(db, revision)
    if row.get("kind") != "server" or row["serial"] != serial or row["revision"] != revision:
        raise ValueError("登记信息已变化，请刷新后重新配置。")
    if not machine.get("bmc_mac_address"):
        raise ValueError("保存系统配置前请补充 BMC MAC。")
    if not http and row.get("secret") and not machine.get("bmc_password"):
        if machine.get("bmc_username") or machine.get("bmc_ip_address") != row["bmc_ip"]:
            raise ValueError("更换账号或 BMC 地址时请重新填写凭据。")
        credential = json.loads(secret_path(adapter, row["secret"]).read_text())
        body["machine"] = dict(
            machine, bmc_username=credential["username"], bmc_password=credential["password"]
        )
    return body


# Bind confirmation to this session, workbook and eligible lines without storing credentials.
_SIGNING_KEY = secrets.token_bytes(32)


def spreadsheet(request, owner):
    preview = request.get("preview")
    fields = {"xlsx", "preview"} if preview else {"xlsx", "preview", "ticket"}
    if type(preview) is not bool or set(request) != fields or not owner:
        raise ValueError("请重新选择文件并检查。")
    sheet, rows = workbook_rows(request["xlsx"], collect_errors=True)
    _, headers, _ = rows[0]
    if len(headers) > 1 and headers[1] == "序列号*":
        headers[1] = "序列号"
    if tuple(headers) == HEADERS:
        keys = (*FIELDS[:3], "bmc_mac", *FIELDS[3:])
    elif tuple(headers) == LEGACY:
        keys = FIELDS
    else:
        raise ValueError("表头不匹配，请下载设备模板。")
    if len(rows) == 1:
        raise ValueError("请至少填写一台设备。")
    signer = hmac.new(_SIGNING_KEY, digestmod="sha256")
    signer.update(owner.encode() + b"\0" + request["xlsx"].encode())
    allowed = None
    if not preview:
        ticket = request["ticket"]
        if not isinstance(ticket, str) or len(ticket) > 50000:
            raise ValueError("导入检查无效。")
        signature, _, payload = ticket.partition(".")
        signer.update(payload.encode())
        if not hmac.compare_digest(signer.hexdigest().encode(), signature.encode()):
            raise ValueError("文件或会话已变化，请重新检查。")
        expires, numbers = json.loads(payload)
        if expires < time.time():
            raise ValueError("导入检查已过期，请重新检查。")
        allowed = set(numbers)
    return sheet, [(n, dict(zip(keys, cells)), err) for n, cells, err in rows[1:]], signer, allowed


def identifiers(row):
    for label, value in (
        ("序列号", row["serial"].casefold()),
        ("地址", row["bmc_ip"]),
        ("地址", row["management_ip"]),
        ("控制器 MAC", row.get("bmc_mac", "")),
    ):
        if value:
            yield label, value


def occupied_keys(db, inventory_keys, existing, revision):
    known_serials, known_addresses = inventory_keys
    occupied = {("序列号", s): "设备列表" for s in known_serials}
    occupied.update({("地址", ip): "设备列表" for ip in known_addresses})

    def reserve(serial, *ips, mac=""):
        source = "设备规划 " + (serial or ips[0] or "")
        if serial:
            occupied["序列号", serial.casefold()] = source
        for ip in ips:
            if ip:
                occupied["地址", ip] = source
        if mac:
            occupied["控制器 MAC", mac.lower().replace("-", ":")] = source

    for entry in db.execute("SELECT data FROM device_plans"):
        m = json.loads(entry["data"])["machine"]
        reserve(
            m["chassis_serial_number"],
            m.get("bmc_ip_address"),
            *(n.get("fixed_ip") for n in m.get("interfaces") or []),
            mac=m.get("bmc_mac_address"),
        )
    for entry in db.execute("SELECT data FROM equipment_records WHERE bucket='plans'"):
        m = json.loads(entry["data"])["declaration"]
        reserve(
            m.get("switch_serial_number") or m.get("shelf_serial_number"),
            m.get("bmc_ip_address"),
            m.get("nvos_ip_address"),
            mac=m.get("bmc_mac_address"),
        )
    by_ip = {}
    for record in existing.values():
        if revision and record["revision"] == revision:
            continue
        by_ip[record["bmc_ip"]] = record
        for key in identifiers(record):
            occupied[key] = "已登记设备 " + record["bmc_ip"]
    return occupied, by_ip


def check_rows(values, old, revision, occupied, by_ip, batch, allowed):
    results, candidates, seen = [], [], {}
    for number, value, error in values:
        result = {"line": number, "status": "issue", "reason": ""}
        results.append(result)
        if batch:
            result.update(
                {k: v.strip()[:128] for k, v in value.items() if k not in ("username", "password")}
            )
        try:
            if error:
                raise ValueError(error)
            row = normalize(value)
            if revision and (
                not old
                or old["kind"] != row["kind"]
                or (old["serial"] and old["serial"] != row["serial"])
            ):
                raise ValueError("设备信息已变化，请刷新后重试。")
            if row["management_ip"] == row["bmc_ip"]:
                raise ValueError("管理地址与控制器地址相同。")
        except ValueError as exc:
            if not batch:
                raise
            result["reason"] = str(exc)
            continue
        credential = {k: row.pop(k) for k in ("username", "password")}
        result.update(row, credential_present=bool(credential["password"]))
        candidates.append((result, row, credential))
        for key in identifiers(row):
            seen.setdefault(key, []).append(number)

    staged = []
    for result, row, credential in candidates:
        number = result["line"]
        current = by_ip.get(row["bmc_ip"])
        if batch and current and all(not v or current.get(k, "") == v for k, v in row.items()):
            result.update(status="exists", reason="已登记，保留原资料和凭据")
            continue
        issues = []
        for key in identifiers(row):
            label, val = key
            lines = seen[key]
            if len(lines) > 1:
                other = lines[0] if lines[0] != number else lines[1]
                issues.append(f"{label} {val} 与第 {other} 行重复")
            if key in occupied and (batch or label != "控制器 MAC"):
                issues.append(f"{label} {val} 已被{occupied[key]}占用")
        if issues:
            if not batch:
                raise ValueError("；".join(issues))
            result["reason"] = "；".join(issues)
            continue
        if batch and allowed is not None and number not in allowed:
            result["reason"] = "未在本次确认范围内，请重新检查"
            continue
        result["status"] = "ready"
        staged.append((result, row, credential))
    return results, staged


def register(equipment, body, owner=None):
    if set(body) != {"registration"} or not isinstance(body["registration"], dict):
        raise ValueError("设备登记请求无效。")
    request = body["registration"]
    batch = "xlsx" in request
    if batch:
        sheet, values, signer, allowed = spreadsheet(request, owner)
    else:
        if set(request) - {"device", "revision"}:
            raise ValueError("登记参数无效。")
        sheet, signer, allowed = "", None, None
        values = [(1, request.get("device"), "")]
    revision = request.get("revision", "")
    if not isinstance(revision, str):
        raise ValueError("登记版本无效。")
    created = []
    try:
        with equipment.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = {r["revision"]: r for r in registrations(db)}
            old = existing.get(revision, {})
            occupied, by_ip = occupied_keys(db, equipment.inventory_keys, existing, revision)
            results, staged = check_rows(values, old, revision, occupied, by_ip, batch, allowed)
            if batch and allowed is None:
                payload = json.dumps([int(time.time()) + 900, [r["line"] for r, _, _ in staged]])
                signer.update(payload.encode())
                return {
                    "sheet": sheet,
                    "rows": results,
                    "ticket": signer.hexdigest() + "." + payload,
                }

            for result, row, credential in staged:
                key = old.get("record_id") or "id:" + uuid.uuid4().hex
                row["revision"] = uuid.uuid4().hex
                if credential["password"]:
                    row["secret"] = uuid.uuid4().hex
                    path = secret_path(equipment.adapter, row["secret"])
                    atomic_json(path, credential)
                    created.append(path)
                elif old.get("secret"):
                    if old["bmc_ip"] != row["bmc_ip"]:
                        raise ValueError("更换控制器地址时请重新填写凭据。")
                    row["secret"] = old["secret"]
                db.execute(
                    "INSERT OR REPLACE INTO equipment_records VALUES ('registration',?,?)",
                    (key, json.dumps(row)),
                )
                result["status"] = "saved"
                if batch:
                    result["device"] = registration_item(dict(row, record_id=key))
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return {"count": len(staged), "rows": results} if batch else {"count": len(staged)}
