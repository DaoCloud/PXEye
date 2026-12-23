"""Local equipment facts. Only a separate planning action can create executable intent."""

import base64
import csv
import io
import ipaddress
import json
import re
import uuid

from pxeye.common import atomic_json
from pxeye.domain.workbook import interface_workbook, workbook_csv

FIELDS = ("kind", "serial", "bmc_ip", "management_ip", "rack_id", "username", "password")
HEADERS = (
    "设备类型*",
    "序列号",
    "BMC / PMC 地址*",
    "管理地址",
    "机柜",
    "控制器账号",
    "控制器密码",
)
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
            item = dict(
                id="registration-" + row["record_id"],
                ports=[],
                status="registered",
                kind=row["kind"],
                serial=row["serial"],
                rack_id=row["rack_id"],
                name="" if key else row["bmc_ip"],
                declaration={},
            )
            items.append(item)
        item["registration"] = public(row)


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


def register(equipment, body):
    if set(body) != {"registration"} or not isinstance(body["registration"], dict):
        raise ValueError("设备登记请求无效。")
    request = body["registration"]
    batch = "xlsx" in request
    if batch:
        if set(request) != {"xlsx", "preview"} or type(request["preview"]) is not bool:
            raise ValueError("请选择预览或确认导入。")
        reader = csv.reader(io.StringIO(workbook_csv(request["xlsx"]), newline=""))
        headers = tuple(next(reader, []))
        if headers not in (HEADERS, (HEADERS[0], "序列号*", *HEADERS[2:])):
            raise ValueError("表头不匹配，请下载新增设备模板。")
        values = [dict(zip(FIELDS, cells)) for cells in reader]
    else:
        if set(request) - {"device", "revision"}:
            raise ValueError("登记参数无效。")
        values = [request.get("device")]
    if not values:
        raise ValueError("请至少填写一台设备。")
    revision = request.get("revision", "")
    if not isinstance(revision, str):
        raise ValueError("登记版本无效。")
    staged = []
    created = []
    try:
        with equipment.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = {r["revision"]: r for r in registrations(db)}
            known_serials, known_addresses = equipment.inventory_keys
            serials, addresses = set(known_serials), set(known_addresses)

            def reserve(serial, *ips):
                if serial:
                    serials.add(serial.casefold())
                addresses.update(ip for ip in ips if ip)

            for r in existing.values():
                if not revision or revision != r["revision"]:
                    reserve(r["serial"], r["bmc_ip"], r["management_ip"])
            for entry in db.execute("SELECT data FROM device_plans"):
                m = json.loads(entry["data"])["machine"]
                reserve(
                    m["chassis_serial_number"],
                    m.get("bmc_ip_address"),
                    *(n.get("fixed_ip") for n in m.get("interfaces") or []),
                )
            for entry in db.execute("SELECT data FROM equipment_records WHERE bucket='plans'"):
                m = json.loads(entry["data"])["declaration"]
                reserve(
                    m.get("switch_serial_number") or m.get("shelf_serial_number"),
                    m.get("bmc_ip_address"),
                    m.get("nvos_ip_address"),
                )
            for index, value in enumerate(values, 2):
                try:
                    row = normalize(value)
                    old = existing.get(revision, {})
                    key = old.get("record_id") or "id:" + uuid.uuid4().hex
                    if revision and (
                        old.get("revision") != revision
                        or old["kind"] != row["kind"]
                        or (old["serial"] and old["serial"] != row["serial"])
                    ):
                        raise ValueError("设备信息已变化，请刷新后重试。")
                    if row["serial"] and row["serial"].casefold() in serials:
                        raise ValueError("序列号已登记或重复。")
                    if (
                        row["bmc_ip"] in addresses
                        or row["management_ip"] in addresses
                        or (row["management_ip"] == row["bmc_ip"])
                    ):
                        raise ValueError("控制器或管理地址重复。")
                    reserve(row["serial"], row["bmc_ip"], row["management_ip"])
                    credential = {k: row.pop(k) for k in ("username", "password")}
                    row["revision"] = uuid.uuid4().hex
                    if credential["password"]:
                        row["secret"] = uuid.uuid4().hex
                    elif old.get("secret"):
                        if old["bmc_ip"] != row["bmc_ip"]:
                            raise ValueError("更换控制器地址时请重新填写凭据。")
                        row["secret"] = old["secret"]
                    staged.append((key, row, credential))
                except ValueError as error:
                    if batch:
                        raise ValueError(f"第 {index} 行：{error}") from None
                    raise
            if request.get("preview"):
                return {"rows": [public(r) for _, r, _ in staged]}
            for key, row, credential in staged:
                if credential["password"]:
                    path = secret_path(equipment.adapter, row["secret"])
                    atomic_json(path, credential)
                    created.append(path)
                db.execute(
                    "INSERT OR REPLACE INTO equipment_records VALUES ('registration',?,?)",
                    (key, json.dumps(row)),
                )
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return {"count": len(staged)}
