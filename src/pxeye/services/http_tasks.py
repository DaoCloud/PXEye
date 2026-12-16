"""Task-creation inputs for the HTTP install mode: no NICo read or write.

The execution device comes from the PXEye-local inventory (``installation/local_inventory``),
the install profile and the saved device plan (SQLite ``device_plans``, read through
``DevicePlans.get``).  Nothing here calls ``Onboarding.observed/inventory_row``,
``Adapter.preflight`` or any Core RPC/CLI.  BMC reachability and BIOS facts are read later by
``HttpInstaller.preflight`` when the task runs.

``preflight(...)`` returns the same check shape the batch/single submit paths consume
(``installation_plan``, ``execution_device``, ``scope``, ``snapshot``, ``mode``...).
"""

import ipaddress
import re
import time

from pxeye.common import digest
from pxeye.installation import http_assess, local_inventory

HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
PROFILE_KEYS = ("architecture", "os_release", "ssh_user", "dns", "timezone", "dns_checks", "http_checks")


def allows_reinstall(body_mode, allow_reinstall=False):
    """HTTP has no Instance; "reinstall" only means the operator allows an existing system.

    The flag alone never authorises anything: submit additionally requires ``confirm_reinstall``
    to list every device serial of the batch."""
    return bool(allow_reinstall) or body_mode == "reinstall"


def task_mode(body_mode, allow_reinstall=False):
    return "reinstall" if allows_reinstall(body_mode, allow_reinstall) else "first_install"


def _profile(adapter, profile_id):
    from pxeye.services.profiles import InstallProfiles

    library = adapter.profiles or InstallProfiles(adapter)
    return library.get(profile_id)


def _host_interface(saved):
    machine = (saved or {}).get("machine") or {}
    hosts = [
        n
        for n in machine.get("interfaces", [])
        if n.get("primary") and n.get("role", "host") in ("host", "unspecified", 0, 1)
    ]
    return hosts[0] if len(hosts) == 1 else {}


def _network(row, host):
    boot_mac = row.get("boot_mac") or host.get("mac_address") or ""
    ip = row.get("management_ip") or host.get("fixed_ip")
    gateway = row.get("gateway") or host.get("fixed_gateway")
    mask = row.get("prefixlen") or host.get("fixed_mask")
    if not boot_mac or not ip or not gateway or not mask:
        raise ValueError("请先在设备规划保存主启动 MAC、管理地址、掩码和网关。")
    try:
        target = ipaddress.IPv4Interface("%s/%s" % (ip, mask))
        gw = ipaddress.IPv4Address(gateway)
        if (
            target.ip in (target.network.network_address, target.network.broadcast_address)
            or gw not in target.network
            or gw == target.ip
        ):
            raise ValueError()
    except ValueError:
        raise ValueError("管理地址、掩码和网关必须完整且属于同一有效 IPv4 子网。") from None
    return {
        "boot_mac": boot_mac.lower(),
        "management_ip": str(target.ip),
        "prefixlen": target.network.prefixlen,
        "gateway": str(gw),
    }


def reject_disk_conflict(adapter, resources, serial, disk_serial):
    """A requested ``disk_serial`` must equal the saved plan's system disk: never silently ignored.

    Raises ``ValueError`` (HTTP 400) naming both serials. Absent/``None``/empty means "use the plan".
    This is a request/plan mismatch, not an operator confirmation (``confirm_serials`` /
    ``confirm_reinstall`` / ``confirm_disk``); confirming cannot override it."""
    if disk_serial in (None, ""):
        return
    if not isinstance(disk_serial, str):
        raise ValueError("请求中的 disk_serial 需为字符串。")
    from pxeye.services.device_plans import DevicePlans

    saved = DevicePlans(adapter, resources).get(serial) or {}
    planned = (saved.get("intent") or {}).get("disk_serial")
    if planned and planned != disk_serial:
        raise ValueError(
            "设备 %s：请求的系统盘序列号 %s 与设备规划保存的系统盘序列号 %s 不一致，已拒绝预检。"
            "请去掉请求中的 disk_serial（沿用规划），或先在设备规划中修改系统盘；"
            "此冲突不能通过 confirm_serials / confirm_reinstall 等确认项放行。"
            % (serial, disk_serial, planned)
        )


def build(adapter, resources, serial, hostname, *, profile_id=None, disk_serial=None):
    """Return ``(plan, device)`` for one local device; raises ``ValueError`` when incomplete."""
    from pxeye.services.device_config import DeviceConfig
    from pxeye.services.device_plans import DevicePlans

    if not isinstance(serial, str) or not SERIAL.fullmatch(serial):
        raise ValueError("执行用序列号需为 1–128 位字母、数字、点、下划线或短横线。")
    row = local_inventory.get(adapter, serial)
    if not row:
        raise ValueError("设备尚未登记到 PXEye 本地设备清单；HTTP 引导装机不读取 NICo 设备声明。")
    saved = DevicePlans(adapter, resources).get(serial)
    intent = (saved or {}).get("intent") or {}
    profile_id = (
        profile_id or intent.get("profile_id") or row.get("first_install_profile") or row.get("profile")
    )
    if not profile_id:
        raise ValueError("请先在设备规划中选择安装方案。")
    profile = _profile(adapter, profile_id)
    if row.get("architecture") and row["architecture"] != profile["architecture"]:
        raise ValueError("OS 方案架构与本地设备记录不兼容。")
    disk = disk_serial or intent.get("disk_serial") or row.get("disk_serial")
    if not disk or not isinstance(disk, str) or len(disk) > 128 or any(c in disk for c in "*?[]\n\r"):
        raise ValueError("请指定系统盘序列号；擦盘门闩需要绑定目标盘。")
    if not row.get("redfish_system"):
        raise ValueError("本地设备记录缺少 Redfish System 路径，请在设备登记页重新登记。")
    net = _network(row, _host_interface(saved))
    device = {k: profile[k] for k in PROFILE_KEYS if k in profile}
    device.update(
        serial=serial,
        profile=profile_id,
        first_install_profile=profile_id,
        machine_id=None,
        instance_id=None,  # replaced by a per-task id at submit; HTTP mode has no Instance
        bmc_ip=row["bmc_ip"],
        bmc_mac=row["bmc_mac"],
        bmc_credential_file=row["bmc_credential_file"],
        credential_source="file",
        bmc_accept_self_signed=row.get(
            "bmc_accept_self_signed", adapter.config.get("bmc_accept_self_signed", True)
        ),
        redfish_system=row["redfish_system"],
        model=row.get("model"),
        disk_serial=disk,
        disk_wwn=None,
        boot_adapter="standard",
        baseline_file=profile["baseline_file"],
        **net,
    )
    plan = {
        "serial": serial,
        "current_management_ip": None,
        **net,
        "declaration_revision": digest(row),
        "execution_revision": digest(adapter.config),
        "profile_id": profile_id,
        "profile_revision": digest(profile),
        "disk_serial": disk,
    }
    if saved and intent.get("profile_id"):
        # Same intent/profile/storage/login resolution as the native path (SQLite only).
        DeviceConfig(adapter, resources).bind(plan, device)
    return plan, device


def bmc_checks(adapter, device, allow):
    """Read-only BMC view at batch time: ``(checks, reinstall)``; unreadable means unknown/blocked.

    ``checks`` use the batch check shape; ``reinstall`` is the per-device judgement shown to the
    operator.  The same ``http_assess`` functions run again when the task executes."""
    from pxeye.clients.redfish import REDFISH_DEADLINE

    token = REDFISH_DEADLINE.set(time.monotonic() + 30)
    try:
        credential = adapter.credentials(device)

        def read(path):
            return adapter.redfish_read(device["bmc_ip"], path, credential)

        base = device["redfish_system"]
        try:
            system = read(base)
        except http_assess.READ_ERRORS:
            system = None
        if system is None:
            assessment = {"state": "unknown", "detail": "BMC 无法访问", "facts": {}}
            disk = [("规划系统盘序列号存在于 BMC 磁盘清单", False, "无法读取 BMC 磁盘清单，未能核对系统盘")]
        else:
            assessment = http_assess.existing_system(read, base)
            disk = http_assess.disk_checks(read, system, device)
    except http_assess.READ_ERRORS:
        assessment = {"state": "unknown", "detail": "BMC 凭据或连接不可用", "facts": {}}
        disk = [("规划系统盘序列号存在于 BMC 磁盘清单", False, "无法读取 BMC 磁盘清单，未能核对系统盘")]
    finally:
        REDFISH_DEADLINE.reset(token)
    passed, detail = http_assess.reinstall_verdict(assessment, allow)
    checks = [{"name": "目标机无既有系统，或已确认重装", "passed": passed, "detail": detail}]
    checks += [{"name": n, "passed": ok, "detail": d} for n, ok, d in disk]
    reinstall = {
        "state": assessment["state"],
        "label": http_assess.STATE_LABEL[assessment["state"]],
        "detail": assessment["detail"],
        "allow_reinstall": allow,
        "will_overwrite": assessment["state"] != "none" and allow,
    }
    return checks, reinstall


def preflight(
    adapter, resources, serial, hostname, *, body_mode="auto", profile_id=None, disk_serial=None,
    allow_reinstall=False,
):
    reject_disk_conflict(adapter, resources, serial, disk_serial)
    checks, plan, device, snapshot = [], None, None, {}
    reinstall = None
    allow = allows_reinstall(body_mode, allow_reinstall)
    mode = task_mode(body_mode, allow_reinstall)
    try:
        if not isinstance(hostname, str) or not HOSTNAME.fullmatch(hostname):
            raise ValueError("hostname 使用 1–63 位小写字母、数字和短横线。")
        plan, device = build(
            adapter, resources, serial, hostname, profile_id=profile_id, disk_serial=disk_serial
        )
        checks.append(
            {"name": "本地设备记录、安装方案与网络规划", "passed": True, "detail": "实际检查通过"}
        )
        rendered = adapter.render(
            device,
            {
                "id": "PREFLIGHT",
                "hostname": hostname,
                "actor": "preflight",
                "mode": mode,
                "installation_plan": plan,
            },
        )
        import yaml

        snapshot["baseline_sha256"] = digest(adapter.baseline(device))
        snapshot["rendered_network"] = yaml.safe_load(rendered["user_data"])["autoinstall"]["network"]
        checks.append(
            {
                "name": "逐机安装配置渲染",
                "passed": True,
                "detail": "实际检查通过；BMC、BIOS 与材料在任务执行前由 HTTP 预检只读核对",
            }
        )
        extra, reinstall = bmc_checks(adapter, device, allow)
        checks.extend(extra)
    except (ValueError, RuntimeError, KeyError, TypeError) as error:
        checks.append({"name": "HTTP 装机条件", "passed": False, "detail": str(error)})
    disk = (plan or {}).get("disk_serial", disk_serial)
    return {
        "mode": mode,
        "allow_reinstall": allow,
        "reinstall": reinstall,
        "device": serial,
        "hostname": hostname,
        "profile_id": (plan or {}).get("profile_id", profile_id),
        "disk_serial": disk,
        "hardware_checked_at": None,
        "passed": all(c["passed"] for c in checks),
        "checked_at": time.time(),
        "checks": checks,
        "snapshot": snapshot,
        "installation_plan": plan,
        "execution_device": device,
        "scope": {
            "disk_serial": disk,
            "management_ip": (plan or {}).get("management_ip"),
            "current_management_ip": None,
            "instance_id": None,
            "profile": (plan or {}).get("profile_id", profile_id),
        },
    }


def single(adapter, serial, hostname):
    """``/api/preflight`` equivalent for HTTP mode (profile and disk come from the device plan)."""
    from pxeye.services import install_mode

    check = preflight(adapter, adapter.resources, serial, hostname)
    snap = install_mode.snapshot(adapter)
    check.update(install_mode=snap["mode"], install_mode_revision=snap["revision"])
    return check
