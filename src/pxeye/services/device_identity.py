"""Shared Redfish device classification and management-MAC verification."""

import ipaddress
import re
import time

from pxeye.clients.errors import RedfishRequestError
from pxeye.clients.redfish import REDFISH_DEADLINE

MAX_CHASSIS_MEMBERS = 32
# Some BMCs list individual accelerator components alongside real enclosures.
# These cannot identify the host or provide its NICs. Keep enclosure, switch,
# power shelf and unfamiliar links subject to the usual identity checks.
COMPONENT_CHASSIS = re.compile(
    r"/redfish/v1/Chassis/HGX_(?:BMC|CPLD|CPU|FPGA|GPU|(?:ERoT|IRoT)(?:_(?:BMC|CPU|FPGA|GPU))?)_\d+/?",
    re.IGNORECASE,
)


def field(report, name):
    """Accept Redfish fields and NICo's camel/snake-case exploration fields."""
    aliases = {
        "SerialNumber": ("serialNumber", "serial_number"),
        "SystemType": ("systemType", "system_type"),
        "IPv4Addresses": ("ipv4Addresses", "ipv4_addresses"),
        "MACAddress": ("macAddress", "mac_address"),
        "EthernetInterfaces": ("ethernetInterfaces", "ethernet_interfaces"),
    }
    for key in (name, name[:1].lower() + name[1:], *aliases.get(name, ())):
        if key in report:
            return report[key]
    return None


def text(report, name):
    value = field(report, name)
    return value.strip() if isinstance(value, str) else ""


def serial_number(report):
    serial = text(report, "SerialNumber")
    if not serial or len(serial) > 128 or any(ord(c) < 32 for c in serial):
        raise ValueError("已识别设备类型，但没有有效的硬件 SN。")
    return serial


def identity(kind, report, source):
    serial = serial_number(report)
    if kind == "server" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", serial):
        raise ValueError("BMC 返回的主机 SN 无效。")
    system_path = report.get("@odata.id") if source == "system" else None
    return {
        "kind": kind,
        "serial": serial,
        "system_path": system_path if isinstance(system_path, str) else None,
        "model": text(report, "Model"),
        "manufacturer": text(report, "Manufacturer"),
        "nics": [],
        "evidence": {
            source + "_id": text(report, "Id"),
            "manufacturer": text(report, "Manufacturer"),
        },
    }


def classify_chassis(chassis):
    """Match NICo's supported NVLink switch and power-shelf identities."""
    recognized = []
    for report in chassis:
        ident, maker = text(report, "Id").lower(), text(report, "Manufacturer").lower()
        delta_shelf = "delta" in maker and (
            ident == "chassis" or re.search(r"power.*shelf", ident) is not None
        )
        if "mgx_nvswitch_0" in ident:
            kind = "switch"
        elif "powershelf" in ident or delta_shelf or (ident == "chassis" and "lite-on" in maker):
            kind = "power_shelf"
        else:
            continue
        recognized.append(identity(kind, report, "chassis"))
    if len(recognized) > 1:
        raise ValueError("返回多个受支持 Chassis，无法唯一确认设备身份。")
    return recognized[0] if recognized else {"kind": "unknown"}


def classify_device(chassis, systems):
    """Classify from observed hardware, independent of a user's declared type."""
    result = classify_chassis(chassis)
    if result["kind"] != "unknown":
        return result
    dpus = [s for s in systems if text(s, "Id").lower() in ("bluefield", "bluefield_0")]
    physical = [
        s
        for s in systems
        if text(s, "SerialNumber")
        and (text(s, "SystemType") or "Physical").lower() == "physical"
        and s not in dpus
    ]
    if dpus:
        if len(dpus) != 1 or physical:
            raise ValueError("返回多个主机或 DPU System，无法唯一确认设备身份。")
        system = dpus[0]
        if not text(system, "SerialNumber"):
            cards = [c for c in chassis if text(c, "Id").lower() == "card1"]
            if len(cards) == 1:
                system = dict(system, SerialNumber=text(cards[0], "SerialNumber"))
        return identity("dpu", system, "system")
    # ASUS GB300 exposes the NVIDIA HGX baseboard as a second Physical System.
    # Prefer the actual ASUS host System_0, without weakening uniqueness checks
    # for other platforms.
    asus_hosts = [
        s
        for s in physical
        if text(s, "Id").casefold() == "system_0"
        and text(s, "Manufacturer").casefold().startswith("asustek computer inc")
    ]
    if len(asus_hosts) == 1:
        return identity("server", asus_hosts[0], "system")
    if len(physical) == 1:
        return identity("server", physical[0], "system")
    if physical:
        raise ValueError("未返回唯一物理主机 SN；请核对机型和 BMC。")
    other = [s for s in systems if text(s, "SerialNumber")]
    if len(other) == 1:
        return identity("other", other[0], "system")
    raise ValueError("未返回可唯一识别的设备类型和硬件 SN；请核对机型和 BMC / PMC。")


def members(read, path, limit, label, *, skip_not_found=False):
    collection = read(path)
    return read_members(read, collection, limit, label, skip_not_found=skip_not_found)


def read_members(read, collection, limit, label, *, skip_not_found=False, exclude=None):
    links = collection.get("Members", [])
    if not isinstance(links, list) or len(links) > limit:
        raise ValueError(label + "数量超出支持范围。")
    result = []
    for member in links:
        if exclude and isinstance(member["@odata.id"], str) and exclude(member["@odata.id"]):
            continue
        try:
            report = read(member["@odata.id"])
            if isinstance(report, dict) and not report.get("@odata.id"):
                report = dict(report, **{"@odata.id": member["@odata.id"]})
            result.append(report)
        except RedfishRequestError as error:
            if not (skip_not_found and error.status == 404):
                raise
            continue
    return result


def identity_chassis(read):
    collection = read("/redfish/v1/Chassis")
    chassis = read_members(
        read,
        collection,
        MAX_CHASSIS_MEMBERS,
        "Chassis",
        skip_not_found=True,
        exclude=COMPONENT_CHASSIS.fullmatch,
    )
    # Filtering or a missing member must not enable the single-enclosure NIC fallback.
    return chassis, len(collection.get("Members", [])) == 1


def read_registration_identity(adapter, address, credential):
    """Read chassis identity, controller MACs or system identity within one shared deadline."""

    def read(path):
        return adapter.redfish_read(address, path, credential)

    token = REDFISH_DEADLINE.set(time.monotonic() + 15)
    try:
        try:
            chassis, _ = identity_chassis(read)
        except RedfishRequestError as error:
            if error.status != 404:
                raise
            chassis = []
        result = classify_chassis(chassis)
        if result["kind"] == "unknown":
            result = classify_device(chassis, members(read, "/redfish/v1/Systems", 16, "System"))
        if result["kind"] in ("server", "switch", "power_shelf"):
            try:
                result["manager_interfaces"] = manager_interfaces(read)
            except (RedfishRequestError, ValueError, KeyError, TypeError, AttributeError):
                result["manager_interfaces"] = []
        return result
    finally:
        REDFISH_DEADLINE.reset(token)


def chassis_identity(adapter, address, credential):
    read = lambda path: adapter.redfish_read(address, path, credential)
    return classify_chassis(members(read, "/redfish/v1/Chassis", MAX_CHASSIS_MEMBERS, "Chassis"))


def verify_manager_mac(adapter, address, hardware, credential):
    read = lambda path: adapter.redfish_read(address, path, credential)
    _verify_manager_mac(read, hardware)


def _verify_manager_mac(read, hardware):
    reported = set()
    for manager in members(read, "/redfish/v1/Managers", 16, "Manager"):
        path = (field(manager, "EthernetInterfaces") or {}).get("@odata.id")
        if path:
            reported.update(
                text(nic, "MACAddress").lower() for nic in members(read, path, 64, "Manager 接口")
            )
    if hardware.lower() not in reported:
        raise ValueError("BMC / PMC 报告的管理 MAC 与观察端点不符。")


def processor_inventory(read, system):
    models, architectures, seen = [], set(), set()

    def collect(link, depth=0):
        if not isinstance(link, dict) or depth > 1:
            return
        path = link.get("@odata.id")
        if not isinstance(path, str) or path in seen or len(seen) >= 33:
            return
        seen.add(path)
        try:
            report = read(path)
        except (RuntimeError, ValueError, OSError):
            return
        if not isinstance(report, dict):
            return
        if isinstance(report.get("Members"), list):
            for member in report["Members"][:32]:
                collect(member, depth + 1)
            return
        if (
            report.get("ProcessorType") not in (None, "CPU")
            or (report.get("Status") or {}).get("State") == "Absent"
        ):
            return
        model = text(report, "Model")
        if model and model not in models:
            models.append(model)
        architecture = text(report, "InstructionSet") or text(report, "ProcessorArchitecture")
        if architecture:
            architectures.add(architecture.casefold())

    collect(system.get("Processors"))
    links = (system.get("Links") or {}).get("Processors")
    if isinstance(links, list):
        for link in links[:32]:
            collect(link)
    summary = system.get("ProcessorSummary")
    if not models and isinstance(summary, dict) and text(summary, "Model"):
        models.append(text(summary, "Model"))
    names = {"x86-64": "x86_64", "x86_64": "x86_64", "aarch64": "aarch64", "arm-a64": "aarch64"}
    return {
        "cpu_models": models,
        "architecture": names.get(architectures.pop()) if len(architectures) == 1 else None,
    }


def read_device_identity(adapter, address, hardware, credential, *, processors=False):
    """Read once per resource, classify, then verify the observed management MAC."""
    cache = {}

    def read(path):
        if path not in cache:
            cache[path] = adapter.redfish_read(address, path, credential)
        return cache[path]

    chassis, single_chassis = identity_chassis(read)
    result = classify_chassis(chassis)
    systems = []
    if result["kind"] == "unknown":
        systems = members(read, "/redfish/v1/Systems", 16, "System")
        result = classify_device(chassis, systems)
    _verify_manager_mac(read, hardware)
    if result["kind"] == "server":
        system = next(s for s in systems if text(s, "SerialNumber") == result["serial"])
        path = (field(system, "EthernetInterfaces") or {}).get("@odata.id")
        ethernet = members(read, path, 64, "主机接口") if path else []
        from pxeye.services.redfish_nics import host_nics

        # Optional PCI inventory must not turn a successful identity read into
        # an unbounded walk through slow or unsupported firmware resources.
        deadline = time.monotonic() + 15
        existing = REDFISH_DEADLINE.get()
        token = REDFISH_DEADLINE.set(min(existing, deadline) if existing else deadline)
        try:
            result["nics"] = host_nics(
                read, system, chassis, ethernet, hardware.lower(), single_chassis=single_chassis
            )
        finally:
            REDFISH_DEADLINE.reset(token)
        if processors:
            deadline = time.monotonic() + 5
            token = REDFISH_DEADLINE.set(min(existing, deadline) if existing else deadline)
            try:
                result["processor_inventory"] = processor_inventory(read, system)
            finally:
                REDFISH_DEADLINE.reset(token)
    return result


def read_server_identity(adapter, address, hardware, credential):
    result = read_device_identity(adapter, address, hardware, credential)
    if result["kind"] != "server":
        raise ValueError("此端点不是物理服务器，不能通过主机装机入口纳管。")
    return result


MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")


def manager_interfaces(read):
    """Read current addresses from the same Manager resources as the MACs."""
    interfaces = []
    for manager in members(read, "/redfish/v1/Managers", 16, "Manager"):
        path = (field(manager, "EthernetInterfaces") or {}).get("@odata.id")
        if not path:
            continue
        for nic in members(read, path, 64, "Manager 接口"):
            mac = text(nic, "MACAddress").lower().replace("-", ":")
            if not MAC.fullmatch(mac) or mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
                continue
            name = (
                text(nic, "Id")
                or text(nic, "Name")
                or text(nic, "@odata.id").rstrip("/").split("/")[-1]
            )
            addresses = set()
            entries = field(nic, "IPv4Addresses")
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                try:
                    ip = ipaddress.IPv4Address(text(entry, "Address"))
                except ValueError:
                    continue
                if not ip.is_unspecified:
                    addresses.add(str(ip))
            interfaces.append({"name": name, "ips": sorted(addresses), "mac": mac})
    return interfaces


def manager_macs(read):
    return sorted({nic["mac"] for nic in manager_interfaces(read)})


def read_local_identity(adapter, address, credential, *, expected_serial=None):
    """Read-only identity of one physical server for the PXEye-local inventory (GET only).

    There is no observed BMC MAC to verify against, so the Manager's own Ethernet MACs are
    returned as candidates (``bmc_mac_candidates``); the caller decides when more than one.
    """
    cache = {}

    def read(path):
        if path not in cache:
            cache[path] = adapter.redfish_read(address, path, credential)
        return cache[path]

    chassis, single_chassis = identity_chassis(read)
    result = classify_chassis(chassis)
    systems = []
    if result["kind"] == "unknown":
        systems = members(read, "/redfish/v1/Systems", 16, "System")
        result = classify_device(chassis, systems)
    if result["kind"] != "server":
        raise ValueError("此端点不是物理服务器，不能登记为装机设备。")
    if expected_serial and result["serial"] != expected_serial:
        raise ValueError("BMC 返回的序列号 %s 与预期序列号不一致，已拒绝。" % result["serial"])
    system = next(s for s in systems if s.get("@odata.id") == result["system_path"])
    macs = manager_macs(read)
    if not macs:
        raise ValueError("BMC 未报告 Manager 以太网口 MAC，无法确定 BMC MAC。")
    path = (field(system, "EthernetInterfaces") or {}).get("@odata.id")
    ethernet = members(read, path, 64, "主机接口") if path else []
    from pxeye.services.redfish_nics import host_nics

    existing = REDFISH_DEADLINE.get()
    deadline = time.monotonic() + 15
    token = REDFISH_DEADLINE.set(min(existing, deadline) if existing else deadline)
    try:
        nics = host_nics(
            read,
            system,
            chassis,
            ethernet,
            macs[0] if len(macs) == 1 else "",
            single_chassis=single_chassis,
        )
    finally:
        REDFISH_DEADLINE.reset(token)
    deadline = time.monotonic() + 5
    token = REDFISH_DEADLINE.set(min(existing, deadline) if existing else deadline)
    try:
        processors = processor_inventory(read, system)
    finally:
        REDFISH_DEADLINE.reset(token)
    return result | {
        "nics": [n for n in nics if n.get("mac_address", "").lower() not in macs],
        "bmc_mac_candidates": macs,
        "power_state": text(system, "PowerState") or None,
        "architecture": processors["architecture"],
        "cpu_models": processors["cpu_models"],
    }
