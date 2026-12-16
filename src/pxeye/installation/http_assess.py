"""Read-only BMC assessments for the HTTP install mode (shared by batch and task preflight).

Everything here treats "could not read" as *unknown*, never as "fine":

* ``existing_system`` -> ``existing`` | ``none`` | ``unknown`` from the BootOptions collection;
* ``disk_checks`` -> the planned system disk must be in the BMC disk inventory and satisfy the
  profile's storage rule (``installation.storage_policy``).

``read(path)`` is any callable returning the parsed Redfish document (raises on failure).
"""

from pxeye.installation import http_boot_profile as profiles
from pxeye.installation.storage_policy import minimum_disk_bytes, normalize_storage, select_disk

READ_ERRORS = (RuntimeError, ValueError, OSError, KeyError, TypeError, AttributeError)
BOOT_OPTION_LIMIT = 64
STATE_LABEL = {"existing": "已有系统", "none": "无系统", "unknown": "未知"}
FIELD_LABEL = {"serial": "序列号", "model": "型号", "capacity": "容量", "protocol": "介质/协议"}


def boot_options(read, base):
    """``(options, error)``; any failed, truncated or malformed read is an error."""
    try:
        collection = read(base + "/BootOptions")
        members = collection["Members"]
        if not isinstance(members, list) or collection.get("Members@odata.nextLink"):
            return [], "BootOptions 清单不完整"
        if len(members) > BOOT_OPTION_LIMIT:
            return [], "BootOptions 超出读取上限"
        options = [read(member["@odata.id"]) for member in members]
        if not all(isinstance(option, dict) for option in options):
            return [], "BootOptions 成员格式无效"
        return options, None
    except READ_ERRORS as error:
        return [], "BootOptions 读取失败（%s）" % type(error).__name__


def existing_system(read, base):
    """Three-state judgement plus the parsed boot-option facts.

    ``existing``: a disk (``HD(``) boot option is present.  ``none``: options were read and parsed
    and none is a disk.  ``unknown``: unreadable, truncated, unparsable, or an empty collection
    (a BMC that lists nothing says nothing about the disk)."""
    options, error = boot_options(read, base)
    empty = {"lom_mac": None, "http_option": False, "disk_os": False}
    if error:
        return {"state": "unknown", "detail": error, "facts": empty}
    if not options:
        return {"state": "unknown", "detail": "BMC 未报告任何启动项", "facts": empty}
    try:
        facts = profiles.boot_option_facts(options)
    except READ_ERRORS as error:
        return {"state": "unknown", "detail": "启动项解析失败（%s）" % type(error).__name__, "facts": empty}
    state = "existing" if facts["disk_os"] else "none"
    return {"state": state, "detail": "", "facts": facts}


def reinstall_verdict(assessment, allow_reinstall):
    """``(passed, detail)`` for the "no system, or reinstall confirmed" check."""
    state = assessment["state"]
    if state == "none":
        return True, "未发现磁盘系统启动项" + ("（已勾选允许重装，本次无需覆盖）" if allow_reinstall else "")
    if allow_reinstall:
        return True, "判定：%s；操作员已确认允许覆盖规划系统盘上的现有数据" % STATE_LABEL[state]
    if state == "existing":
        return False, "发现已有磁盘系统启动项"
    return False, "无法读取 BMC 启动项，无法确认目标机没有系统（%s）" % assessment["detail"]


def _is_default_rule(rule):
    return (
        rule["selection"] == "unique"
        and rule["disk_type"] == "any"
        and not rule["serial_pattern"]
        and not rule["model_pattern"]
        and rule["min_gib"] is None
        and rule["max_gib"] is None
    )


def _needed_fields(rule):
    needed = set()
    if rule["serial_pattern"]:
        needed.add("serial")
    if rule["model_pattern"] or rule["selection"] == "identical":
        needed.add("model")
    if (
        rule["selection"] in ("largest", "smallest", "identical")
        or rule["min_gib"] is not None
        or rule["max_gib"] is not None
    ):
        needed.add("capacity")
    if rule["disk_type"] == "nvme":
        needed.add("protocol")
    return needed


def scout_shape(rows):
    """Map Redfish rows to the shape ``select_disk`` expects (Scout disks).

    serial -> serial; model -> model; CapacityBytes -> size_bytes; Protocol == NVMe -> is_nvme.
    Rows without a serial cannot be matched by the installer and are dropped here."""
    return [
        {
            "serial": row["serial"],
            "model": row.get("model") or "",
            "size_bytes": row.get("capacity_bytes"),
            "is_nvme": str(row.get("protocol") or "").casefold() == "nvme",
        }
        for row in rows
        if isinstance(row.get("serial"), str) and row["serial"]
    ]


def disk_checks(read, system, device):
    """List of ``(name, passed, detail)`` for the planned system disk (never raises)."""
    from pxeye.services.redfish_disks import collect_disks

    name = "规划系统盘序列号存在于 BMC 磁盘清单"
    planned = device["disk_serial"]
    try:
        inventory = collect_disks(read, system)
        rows = inventory["rows"]
        serials = [r.get("serial") for r in rows]
        members = set(inventory["member_serials"])
    except READ_ERRORS:
        return [(name, False, "无法读取 BMC 磁盘清单，未能核对系统盘")]
    if planned not in serials and planned not in members:
        return [(name, False, "BMC 磁盘清单中没有序列号 %s" % planned)]
    if serials.count(planned) > 1:
        return [(name, False, "BMC 磁盘清单中序列号 %s 不唯一" % planned)]
    checks = [(name, True, "")]
    try:
        rule = normalize_storage(device.get("storage"))
    except ValueError as error:
        return checks + [("系统盘符合方案存储策略", False, str(error))]
    label = "系统盘符合方案存储策略"
    row = next((r for r in rows if r.get("serial") == planned), None)
    # Capacity floor (EFI + root) whenever the BMC reports the capacity.
    if row and row.get("capacity_bytes") and row["capacity_bytes"] < minimum_disk_bytes(rule):
        return checks + [(label, False, "规划系统盘容量不足以容纳 EFI 与根分区")]
    if _is_default_rule(rule):
        return checks + [(label, True, "方案未设置选盘规则，以规划的序列号为准")]
    if row is None:
        return checks + [
            (label, False, "规划系统盘只出现在 RAID 成员序列号中，BMC 未报告其型号、容量和协议，无法套用选盘规则")
        ]
    disks = scout_shape(rows)
    for field in sorted(_needed_fields(rule)):
        key = {"serial": "serial", "model": "model", "capacity": "capacity_bytes", "protocol": "protocol"}[field]
        missing = [r for r in rows if not r.get(key)]
        if missing:
            return checks + [
                (label, False, "选盘规则需要「%s」，BMC 未报告该字段（%d 块磁盘缺失）" % (FIELD_LABEL[field], len(missing)))
            ]
    try:
        # Rules only (no explicit serial): the rule must pick exactly the planned disk.
        selection = select_disk(disks, rule, None)
    except ValueError as error:
        return checks + [(label, False, str(error))]
    if selection["serial"] != planned:
        return checks + [
            (label, False, "方案选盘规则（%s）选中的是 %s，与规划系统盘 %s 不一致" % (selection["rule"], selection["serial"], planned))
        ]
    return checks + [(label, True, "选盘规则（%s）唯一选中规划系统盘" % selection["rule"])]
