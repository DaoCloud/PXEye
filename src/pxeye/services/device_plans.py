"""Local, versioned planning. Only explicit execution synchronizes native declarations."""

import copy
import csv
import io
import ipaddress
import json
import logging
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from pxeye.common import atomic_json, atomic_text, digest
from pxeye.services import install_mode
from pxeye.domain.machines import machine_rpc, public_machine, validate_machine, confirms_fields
from pxeye.persistence.store import get_store
from pxeye.services.plan_credentials import PlanCredentials, blanked, secret_fields

LOG = logging.getLogger("pxeye.device_plans")
EXECUTING = ContextVar("device_plan_execution", default={})
BMC_CHOICES = ContextVar("device_plan_bmc_choices", default={})


@contextmanager
def bmc_choice(serial, choice):
    if choice not in ("require_planned", "use_current"):
        raise ValueError("BMC执行选择无效。")
    token = BMC_CHOICES.set(BMC_CHOICES.get() | {serial: choice})
    try:
        yield
    finally:
        BMC_CHOICES.reset(token)


def use_current_bmc(serial):
    return BMC_CHOICES.get().get(serial) == "use_current"


def frozen_plan(action):
    @wraps(action)
    def wrapped(self, task, *args, **kwargs):
        revision = (task.get("installation_plan") or {}).get("device_plan_revision")
        token = EXECUTING.set({task["device"]: revision} if revision else {})
        try:
            with bmc_choice(
                task.get("device", ""),
                (task.get("installation_plan") or {}).get("bmc_choice", "require_planned"),
            ):
                return action(self, task, *args, **kwargs)
        finally:
            EXECUTING.reset(token)

    return wrapped


def redact_secrets(value):
    """Deep copy with every ``*password*`` value emptied (``""``, never a placeholder: an
    exported file that is re-imported must not turn a marker into a real password)."""
    if isinstance(value, dict):
        return {
            k: ""
            if isinstance(k, str) and "password" in k.lower() and not isinstance(v, (dict, list))
            else redact_secrets(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    return copy.deepcopy(value)


def redacted_record(record):
    """Plan record without credentials.  ``bmc_username`` is kept: without the password it is not
    a usable secret, and the field is required for the CSV/JSON round trip and for review."""
    return dict(record, machine=redact_secrets(record.get("machine", {})))


def http_mode(adapter):
    """HTTP boot mode keeps planning local: no NICo network/expected-machine reads."""
    return install_mode.snapshot(adapter)["mode"] == "http"


def plan_records(adapter, db):
    """``{serial: record}`` of the current plans.  In NICo mode the BMC credentials are hydrated
    from the 0600 plan-credential files, so digests/revisions equal those of ``DevicePlans.get``;
    HTTP mode never hydrates."""
    credentials = None if http_mode(adapter) else PlanCredentials(adapter)
    result = {}
    for row in db.execute("SELECT serial,data FROM device_plans"):
        record = json.loads(row["data"])
        result[row["serial"]] = (
            credentials.hydrate(row["serial"], record) if credentials else record
        )
    return result


class DevicePlans:
    def __init__(self, adapter, resources):
        self.adapter, self.resources = adapter, resources
        self.credentials = PlanCredentials(adapter)
        self.store = resources.store or get_store(adapter.data / "console.sqlite3")
        self.directory = adapter.data / "config"

    def get(self, serial, *, current=False):
        revision = None if current else EXECUTING.get().get(serial)
        with self.store.db() as db:
            if revision:
                row = db.execute(
                    "SELECT data FROM device_plan_versions WHERE revision=? AND serial=?",
                    (revision, serial),
                ).fetchone()
                if not row:
                    raise ValueError("任务绑定的规划版本缺失，停止执行。")
            else:
                row = db.execute(
                    "SELECT data FROM device_plans WHERE serial=?", (serial,)
                ).fetchone()
        if not row:
            return {}
        record = json.loads(row["data"])
        if http_mode(self.adapter):
            return record  # HTTP mode never reads the plan credential store
        return self.credentials.hydrate(serial, record, revision)

    def cached_inventory(self):
        path = self.directory / "expected-machines.json"
        return json.loads(path.read_text()).get("expected_machines", []) if path.exists() else []

    def seed(self, rows):
        # Existing resources and secrets are preserved; migration has no Core write.
        from pxeye.common import sha

        sources = {}
        for path in (self.directory / "discovery").glob("*.json"):
            proof = json.loads(path.read_text())
            if proof.get("serial"):
                sources[proof["serial"]] = {
                    n["mac_address"].lower(): {
                        "source": "bmc",
                        "name": n.get("name", ""),
                        "observed_at": proof.get("verified_at"),
                    }
                    for n in proof.get("nics", [])
                }
        with self.store.db() as db:
            for machine in rows:
                serial = machine["chassis_serial_number"]
                path = self.directory / "device-intents" / (sha(serial) + ".json")
                intent = json.loads(path.read_text()) if path.exists() else {}
                record = {
                    "machine": machine,
                    "intent": intent,
                    "source": "nico",
                    "saved_at": 0,
                    "inventory_sources": sources.get(serial, {}),
                }
                if not db.execute(
                    "SELECT 1 FROM device_plans WHERE serial=?", (serial,)
                ).fetchone():
                    self.put(db, serial, record)

    def put(self, db, serial, record):
        """Persist one plan and its immutable version.

        HTTP mode stores no credential at all.  NICo mode moves every password into the 0600
        plan-credential file *first* (a failure aborts the save, so no plaintext is ever written
        to SQLite as a fallback), then stores the blanked record.  The version key stays
        ``digest`` of the full record, so revisions are identical to the pre-migration ones."""
        if http_mode(self.adapter):
            record = redacted_record(record)
            record["machine"]["bmc_username"] = ""
            stored, key = record, digest(record)
        else:
            record = self.credentials.hydrate(serial, record)
            key, fields = digest(record), secret_fields(record.get("machine"))
            if fields:
                try:
                    self.credentials.write(serial, current=fields, versions={key: fields})
                except (OSError, ValueError) as error:
                    LOG.error("cannot store BMC credential for plan %s: %s", serial, type(error).__name__)
                    raise RuntimeError("BMC 凭据文件无法写入，规划未保存；请检查数据目录权限和磁盘空间。") from None
            stored = blanked(record)
        data = json.dumps(stored, ensure_ascii=False)
        db.execute("INSERT OR REPLACE INTO device_plans VALUES (?,?)", (serial, data))
        db.execute("INSERT OR IGNORE INTO device_plan_versions VALUES (?,?,?)", (key, serial, data))

    def inventory(self):
        with self.store.db() as db:
            serials = [
                r["serial"] for r in db.execute("SELECT serial FROM device_plans ORDER BY serial")
            ]
        if not serials:
            # HTTP mode: the local plans are the only source; never fall back to NICo.
            return [] if http_mode(self.adapter) else self.resources.inventory()
        return [copy.deepcopy(self.get(s)["machine"]) for s in serials]

    def create_local_draft(self, local, nics):
        """Seed an editable draft plan for a locally registered server.

        Never replaces an existing plan.  The draft carries identity facts only (serial, BMC
        address/MAC, host port MACs); hostname, profile, system disk, boot MAC and static network
        stay empty for the operator.  The BMC credential is not copied: it lives in the 0600 file.
        Returns ``"created"`` or ``"kept"``.
        """
        serial = local["serial"]
        bmc_mac = local["bmc_mac"].lower()
        interfaces = [
            {
                "mac_address": bmc_mac,
                "role": "host_bmc",
                "ip_allocation": "fixed",
                "fixed_ip": local["bmc_ip"],
                "network_segment_type": 2,
            }
        ] + [
            {"mac_address": n["mac_address"].lower(), "role": "host", "primary": False}
            for n in nics
            if n["mac_address"].lower() != bmc_mac
        ]
        machine = validate_machine(
            {
                "id": str(uuid.uuid4()),
                "chassis_serial_number": serial,
                "bmc_mac_address": bmc_mac,
                "bmc_username": "",
                "bmc_password": "",
                "bmc_ip_address": local["bmc_ip"],
                "bmc_ip_allocation": "Fixed",
                "default_pause_ingestion_and_poweron": True,
                "dpu_policy": "unspecified",
                "dpf_enabled": False,
                "interfaces": interfaces,
            },
            draft=True,
        )
        observed_at = time.time()
        record = {
            "machine": machine,
            "intent": {},
            "source": "local",
            "saved_at": 0,
            "inventory_sources": {
                n["mac_address"].lower(): {
                    "source": "bmc",
                    "name": n.get("name", ""),
                    "observed_at": observed_at,
                }
                for n in nics
            },
        }
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM device_plans WHERE serial=?", (serial,)).fetchone():
                return "kept"
            records = plan_records(self.adapter, db)
            records[serial] = record
            self.validate_conflicts(records)
            self.put(db, serial, record)
        self.export()
        return "created"

    def public(self, serial):
        record = self.get(serial)
        if not record:
            return {"plan_revision": "", "planning_missing": [], "plan_saved": False}
        machine, intent = record["machine"], record["intent"]
        missing = []
        # A locally registered device keeps its BMC credential in a 0600 file, not in the plan.
        if (
            record["source"] != "local"
            and not http_mode(self.adapter)
            and (not machine.get("bmc_username") or not machine.get("bmc_password"))
        ):
            missing.append("BMC 账号")
        if not any(
            n.get("primary") and n.get("role", "host") == "host"
            for n in machine.get("interfaces", [])
        ):
            missing.append("主机启动口")
        if not intent.get("profile_id"):
            missing.append("安装方案")
        if not intent.get("os_id") and not intent.get("profile_id"):
            missing.append("目标 OS")
        if not intent.get("hostname"):
            missing.append("hostname")
        if intent.get("profile_id"):
            from pxeye.services.profiles import InstallProfiles

            try:
                effective = InstallProfiles(self.adapter).resolve(intent)
                v = effective["values"]
                if not v.get("username"):
                    missing.append("OS 用户名")
                if v.get("login_mode") == "password" and not v.get("login_ref"):
                    missing.append("OS 密码")
                if v.get("login_mode") == "key" and not v.get("authorized_keys"):
                    missing.append("OS 公钥")
                missing.extend(effective["problems"])
            except ValueError:
                missing.append("可用安装方案")
        return {
            "plan_revision": digest(record),
            "planning_missing": missing,
            "plan_saved": record["saved_at"] != 0,
            "plan_saved_at": record["saved_at"],
            "planning_state": "draft" if missing else "planned",
            "inventory_sources": record.get("inventory_sources", {}),
            "plan_source": record["source"],
        }

    def prepare(self, body, records):
        if set(body) != {"id", "revision", "machine", "intent"} or not isinstance(
            body["machine"], dict
        ):
            raise ValueError("规划字段不完整。")
        changes = copy.deepcopy(body["machine"])
        serial = changes.get("chassis_serial_number", "")
        old = records.get(serial)
        if body["revision"] != (digest(old) if old else ""):
            raise ValueError("规划已被修改，请刷新后核对；本次内容尚未保存。")
        before = old["machine"] if old else {}
        # Local edits create a new revision; running operations keep their
        # frozen inputs. Execution paths check outstanding address operations.
        if old and any(
            changes.get(k, before.get(k)) != before.get(k) for k in ("chassis_serial_number", "id")
        ):
            raise ValueError("设备身份不能通过规划修改。")
        if (
            old
            and changes.get("bmc_mac_address", before["bmc_mac_address"]).lower()
            != before["bmc_mac_address"].lower()
        ):
            raise ValueError("BMC MAC 不能通过规划修改。")
        if old and body["id"] != before["id"] or not old and body["id"]:
            raise ValueError("规划设备ID不匹配。")
        local = bool(old) and old.get("source") == "local"
        if local or http_mode(self.adapter):
            # A locally registered device keeps its credential in a 0600 file; in HTTP mode no
            # plan (whatever its source) accepts or stores a BMC credential.
            changes["bmc_username"] = changes["bmc_password"] = ""
        elif not changes.get("bmc_password"):
            changes["bmc_password"] = before.get("bmc_password", "")
        machine = validate_machine(before | changes, draft=True)
        machine["id"] = before.get("id") or str(uuid.uuid4())
        pause = before.get("default_pause_ingestion_and_poweron", True)
        if machine.get("default_pause_ingestion_and_poweron", True) != pause:
            raise ValueError("保存规划不能解除硬件准备暂停。")
        machine["default_pause_ingestion_and_poweron"] = pause
        allocation, ip = machine.get("bmc_ip_allocation"), machine.get("bmc_ip_address")
        if allocation in ("Dynamic", "Retained") and ip:
            raise ValueError("动态或保留策略不能指定 BMC IP；请清空规划 IP。")
        host_bmcs = [n for n in machine.get("interfaces", []) if n.get("role") == "host_bmc"]
        if len(host_bmcs) > 1 or any(
            n.get("mac_address", "").lower() != machine["bmc_mac_address"].lower()
            for n in host_bmcs
        ):
            raise ValueError("BMC接口必须唯一并匹配设备BMC MAC。")
        if any(n.get("fixed_ip") and ip and n["fixed_ip"] != ip for n in host_bmcs):
            raise ValueError("BMC顶部与接口规划IP不一致。")
        for nic in machine.get("interfaces", []):
            if nic.get("fixed_ip") and nic.get("fixed_mask"):
                interface = ipaddress.ip_interface(nic["fixed_ip"] + "/" + nic["fixed_mask"])
                if interface.ip in (
                    interface.network.network_address,
                    interface.network.broadcast_address,
                ):
                    raise ValueError("网卡IP不能使用网络或广播地址。")
                if nic.get("fixed_gateway") and (
                    ipaddress.ip_address(nic["fixed_gateway"]) not in interface.network
                    or nic["fixed_gateway"] == nic["fixed_ip"]
                ):
                    raise ValueError("网卡网关与规划IP不一致。")
        from pxeye.services.device_config import DeviceConfig

        intent = DeviceConfig(self.adapter, self.resources).prepare_draft(
            body["intent"], (old or {}).get("intent", {})
        )
        if http_mode(self.adapter):
            # No NICo segments: validate the static addressing and boot port on the device itself.
            DeviceConfig(self.adapter, self.resources).validate_local_networks(
                intent.get("network_bindings", {}), machine
            )
        nics = {n.get("mac_address", "").lower() for n in machine.get("interfaces", [])}
        for mac, network in intent.get("network_bindings", {}).items():
            if mac.lower() not in nics or not isinstance(network, str):
                raise ValueError("子网引用必须对应本设备网卡 MAC。")
        sources = copy.deepcopy((old or {}).get("inventory_sources", {}))
        for nic in machine.get("interfaces", []):
            mac = nic.get("mac_address", "").lower()
            if mac and mac not in {
                n.get("mac_address", "").lower() for n in before.get("interfaces", [])
            }:
                sources[mac] = {"source": "manual"}
        record = {
            "machine": machine,
            "intent": intent,
            "source": "local" if local else "ui",
            "saved_at": time.time(),
            "inventory_sources": sources,
        }
        return serial, record

    def follow_bound_subnets(self, record):
        """A bound subnet is the only source of a host port's mask and gateway.

        The editor only selects a subnet, so a mask that arrived with the
        declaration must not survive as a second, uneditable copy.
        """
        bindings = {
            mac.lower(): network
            for mac, network in (record["intent"].get("network_bindings") or {}).items()
        }
        if not bindings or http_mode(self.adapter):
            return  # HTTP mode: no NICo subnets; mask and gateway are the operator's local values
        try:
            networks = {n["id"]: n for n in self.resources.networks()}
        except Exception:
            # Planning stays available while Core is unreachable; the
            # installation check still compares the address with the subnet.
            return
        for nic in record["machine"].get("interfaces", []):
            network = networks.get(bindings.get(nic.get("mac_address", "").lower()))
            if not network or nic.get("role") == "host_bmc" or not nic.get("fixed_ip"):
                continue
            address = ipaddress.ip_address(nic["fixed_ip"])
            prefix = next(
                (
                    p
                    for p in network["prefixes"]
                    if address.version == 4 and address in ipaddress.ip_network(p["prefix"])
                ),
                None,
            )
            if not prefix:
                raise ValueError(
                    "网卡 "
                    + nic["mac_address"]
                    + " 的规划 IP 不属于所选子网；请先调整规划地址或重新选择子网。"
                )
            nic["fixed_mask"] = str(ipaddress.ip_network(prefix["prefix"]).netmask)
            if prefix.get("gateway"):
                nic["fixed_gateway"] = prefix["gateway"]
            else:
                nic.pop("fixed_gateway", None)

    def installation_selection(
        self, serial, hostname, profile_id=None, disk_serial=None, revision=None
    ):
        """Persist task form edits before checking; no native side effects."""
        record = self.get(serial, current=True)
        if not record and not http_mode(self.adapter):
            self.seed(self.resources.inventory())
            record = self.get(serial, current=True)
        if not record:
            raise ValueError("请先将设备加入清单并保存安装规划。")
        if revision is not None and revision != digest(record):
            raise ValueError("设备规划已变化，请刷新后核对。")
        if self.store.active(serial):
            raise ValueError("设备已有活动任务，不能保存任务准备配置。")
        body = {
            "id": record["machine"]["id"],
            "revision": digest(record),
            "machine": copy.deepcopy(record["machine"]),
            "intent": copy.deepcopy(record["intent"]),
        }
        body["intent"].pop("login_ref", None)
        body["intent"].pop("serial", None)
        body["intent"]["hostname"] = hostname
        if profile_id:
            body["intent"]["profile_id"] = profile_id
        if disk_serial:
            body["intent"]["disk_serial"] = disk_serial
        changed = any(
            record["intent"].get(k) != body["intent"].get(k)
            for k in ("hostname", "profile_id", "disk_serial")
        )
        if changed:
            self.save(body)

    def validate_conflicts(self, records, *, snapshot=None):
        if not http_mode(self.adapter):
            # The NICo snapshot also checks switches/power shelves and native interfaces; in HTTP
            # mode there is no NICo declaration to conflict with, only the local checks below.
            from pxeye.services.equipment import Equipment

            Equipment(self.adapter, self.resources).validate_server_plans(
                records, snapshot=snapshot
            )
        macs, addresses, hostnames = {}, {}, {}
        for serial, record in records.items():
            hostname = record.get("intent", {}).get("hostname")
            if hostname and hostname in hostnames and hostnames[hostname] != serial:
                raise ValueError("hostname 已规划给另一设备：" + hostnames[hostname])
            if hostname:
                hostnames[hostname] = serial
        for serial, record in records.items():
            machine = record["machine"]
            seen = set()
            for mac in [machine["bmc_mac_address"]] + [
                n.get("mac_address", "") for n in machine.get("interfaces", [])
            ]:
                mac = mac.lower()
                if not mac or mac in seen:
                    continue
                seen.add(mac)
                if mac in macs and macs[mac] != serial:
                    raise ValueError("网卡 MAC 已规划给另一设备：" + macs[mac])
                macs[mac] = serial
            own_ips = {}
            entries = [("bmc", machine.get("bmc_ip_address"))] + [
                (
                    "bmc"
                    if n.get("role") == "host_bmc"
                    else n.get("mac_address") or n.get("physical_ifname"),
                    n.get("fixed_ip"),
                )
                for n in machine.get("interfaces", [])
            ]
            for owner, ip in entries:
                if ip and ip in own_ips and own_ips[ip] != owner:
                    raise ValueError("同一设备不同网卡的规划IP冲突。")
                if ip:
                    own_ips[ip] = owner
            for ip in [machine.get("bmc_ip_address")] + [
                n.get("fixed_ip") for n in machine.get("interfaces", [])
            ]:
                if ip and ip in addresses and addresses[ip] != serial:
                    raise ValueError("规划 IP 已被另一设备使用：" + addresses[ip])
                if ip:
                    addresses[ip] = serial

    def save(self, body):
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            records = plan_records(self.adapter, db)
            if "registration_revision" in body:
                from pxeye.services.registration import start_plan

                body = start_plan(db, self.adapter, body, http_mode(self.adapter))
            serial, record = self.prepare(body, records)
            self.follow_bound_subnets(record)
            records[serial] = record
            self.validate_conflicts(records)
            self.put(db, serial, record)
        exported = self.export()
        return {
            "status": "saved",
            "revision": digest(record),
            "exported": exported,
            "serial": serial,
            "detail": "规划已保存；将在独立地址操作或安装时执行。"
            if exported
            else "规划已保存；配置文件导出待修复。",
        }

    def bulk_references(self, profile_id, network_id):
        from pxeye.services.profiles import InstallProfiles

        if network_id and http_mode(self.adapter):
            raise ValueError("HTTP 引导装机模式没有 NICo 子网，请逐机规划管理地址。")

        profile = InstallProfiles(self.adapter).get(profile_id) if profile_id else None
        network = (
            next((n for n in self.resources.networks() if n["id"] == network_id), None)
            if network_id
            else None
        )
        if network_id and (
            not network or network["segment_type"] != "HOST_INBAND" or len(network["prefixes"]) != 1
        ):
            raise ValueError("请选择单前缀的主机管理子网。")
        return {"profile": digest(profile), "network": (network or {}).get("revision")}, network

    def bulk_preview(self, body, owner):
        if set(body) != {"serials", "profile_id", "network_id"}:
            raise ValueError("请选择设备、方案或管理网络。")
        serials = body["serials"]
        if (
            not isinstance(serials, list)
            or not 1 <= len(serials) <= 50
            or any(not isinstance(s, str) for s in serials)
            or len(set(serials)) != len(serials)
        ):
            raise ValueError("每次规划1–50台不同设备。")
        if not body["profile_id"] and not body["network_id"]:
            raise ValueError("请选择要应用的方案或管理网络。")
        refs, network = self.bulk_references(body["profile_id"], body["network_id"])
        with self.store.db() as db:
            records = plan_records(self.adapter, db)
        updates, revisions, rows = {}, {}, []
        for serial in serials:
            old = records.get(serial)
            if not old:
                raise ValueError("设备尚未登记：" + serial)
            machine, intent = copy.deepcopy(old["machine"]), copy.deepcopy(old["intent"])
            before = {"profile_id": intent.get("profile_id"), "network_id": None}
            if body["profile_id"]:
                intent["profile_id"] = body["profile_id"]
            if network:
                hosts = [
                    n
                    for n in machine.get("interfaces", [])
                    if n.get("primary") and n.get("role", "host") == "host"
                ]
                if len(hosts) != 1:
                    raise ValueError(serial + " 请先选择唯一启动/管理MAC。")
                host, prefix = hosts[0], network["prefixes"][0]
                mac = host["mac_address"].lower()
                before["network_id"] = intent.get("network_bindings", {}).get(mac)
                if host.get("fixed_ip") and ipaddress.ip_address(
                    host["fixed_ip"]
                ) not in ipaddress.ip_network(prefix["prefix"]):
                    raise ValueError(
                        serial + " 原管理IP不属于目标子网，请先逐机规划地址；不会自动分配或覆盖IP。"
                    )
                host.update(
                    fixed_mask=str(ipaddress.ip_network(prefix["prefix"]).netmask),
                    fixed_gateway=prefix.get("gateway", ""),
                    network_segment_type=3,
                )
                intent.setdefault("network_bindings", {})[mac] = network["id"]
            # Prepare through the same model; preserve all explicit overrides and credential references.
            clean_intent = {k: v for k, v in intent.items() if k not in ("serial", "login_ref")}
            _, record = self.prepare(
                {
                    "id": machine["id"],
                    "revision": digest(old),
                    "machine": machine,
                    "intent": clean_intent,
                },
                records,
            )
            if (
                old["intent"].get("login_ref")
                and record["intent"].get("login_ref") != old["intent"]["login_ref"]
            ):
                raise ValueError(serial + " 新方案会使设备凭据不兼容，请在设备规划中单独处理。")
            from pxeye.services.profiles import InstallProfiles

            resolved = (
                InstallProfiles(self.adapter).resolve(record["intent"])
                if record["intent"].get("profile_id")
                else {"problems": []}
            )
            if resolved["problems"]:
                raise ValueError(serial + "：" + "；".join(resolved["problems"]))
            records[serial] = record
            updates[serial], revisions[serial] = record, digest(old)
            rows.append(
                {
                    "serial": serial,
                    "before": before,
                    "after": {
                        "profile_id": intent.get("profile_id"),
                        "network_id": body["network_id"] or before["network_id"],
                    },
                    "hostname": intent.get("hostname"),
                    "management_ip": next(
                        (
                            n.get("fixed_ip")
                            for n in machine.get("interfaces", [])
                            if n.get("primary")
                        ),
                        None,
                    ),
                    "overrides": intent.get("override_modes", {}),
                }
            )
        self.validate_conflicts(records)
        key = uuid.uuid4().hex
        atomic_json(
            self.directory / "bulk-plans" / (key + ".json"),
            {
                "owner": owner,
                "expires": time.time() + 900,
                "status": "preview",
                "body": body,
                "references": refs,
                "updates": updates,
                "revisions": revisions,
            },
        )
        return {
            "preview_id": key,
            "rows": rows,
            "detail": "仅保存下次安装规划；保留逐机覆盖、IP和凭据。不修改运行OS或BMC。",
        }

    def bulk_apply(self, body, owner):
        if (
            set(body) != {"preview_id"}
            or not isinstance(body["preview_id"], str)
            or not re_full_id(body["preview_id"])
        ):
            raise ValueError("批量规划预览无效。")
        path = self.directory / "bulk-plans" / (body["preview_id"] + ".json")
        preview = json.loads(path.read_text())
        if (
            preview["owner"] != owner
            or preview["expires"] < time.time()
            or preview["status"] != "preview"
        ):
            raise ValueError("批量规划预览已失效。")
        refs, _ = self.bulk_references(preview["body"]["profile_id"], preview["body"]["network_id"])
        if refs != preview["references"]:
            raise ValueError("方案或子网已变化，请重新预览。")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            records = plan_records(self.adapter, db)
            if any(digest(records.get(s)) != rev for s, rev in preview["revisions"].items()):
                raise ValueError("设备规划已变化，请重新预览；整批未保存。")
            records.update(preview["updates"])
            self.validate_conflicts(records)
            for serial, record in preview["updates"].items():
                self.put(db, serial, record)
        preview["status"] = "saved"
        preview["updates"] = {s: redacted_record(r) for s, r in preview["updates"].items()}
        atomic_json(path, preview)
        return {"status": "saved", "count": len(preview["updates"]), "exported": self.export()}

    # -- one-time, idempotent move of legacy plaintext passwords ----------------------------
    def migrate_credentials(self):
        """Move plaintext BMC passwords out of plans/versions and scrub derived files.

        Per serial, in ONE ``BEGIN IMMEDIATE`` transaction: collect the passwords of the current
        row and of every version row, write+verify the 0600 credential file, and only then blank
        the rows.  If the file cannot be written the transaction is rolled back untouched: the
        legacy row stays the single copy (nothing is lost, nothing is copied elsewhere) and the
        next start / next export retries.  Safe to run repeatedly and on every start.  Returns a
        report without secret values."""
        report = {"moved": 0, "failed": [], "files": 0, "file_errors": []}
        try:
            with self.store.db() as db:
                legacy = sorted(
                    {
                        r["serial"]
                        for table in ("device_plans", "device_plan_versions")
                        for r in db.execute(
                            "SELECT serial,data FROM " + table + " WHERE data LIKE '%password%'"
                        )
                        if secret_fields(json.loads(r["data"]).get("machine"))
                    }
                )
        except (OSError, ValueError) as error:
            report["failed"].append("*:" + type(error).__name__)
            legacy = []
        for serial in legacy:
            try:
                with self.store.db() as db:
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute(
                        "SELECT data FROM device_plans WHERE serial=?", (serial,)
                    ).fetchone()
                    versions = db.execute(
                        "SELECT revision,data FROM device_plan_versions WHERE serial=?", (serial,)
                    ).fetchall()
                    current_fields = (
                        secret_fields(json.loads(current["data"]).get("machine")) if current else {}
                    )
                    version_fields = {
                        r["revision"]: secret_fields(json.loads(r["data"]).get("machine"))
                        for r in versions
                    }
                    version_fields = {k: v for k, v in version_fields.items() if v}
                    if current_fields or version_fields:
                        # A failure here raises before any row is touched: the transaction rolls back.
                        self.credentials.write(
                            serial, current=current_fields or None, versions=version_fields
                        )
                    if current and current_fields:
                        db.execute(
                            "UPDATE device_plans SET data=? WHERE serial=?",
                            (json.dumps(blanked(json.loads(current["data"])), ensure_ascii=False), serial),
                        )
                    for r in versions:
                        if r["revision"] in version_fields:
                            db.execute(
                                "UPDATE device_plan_versions SET data=? WHERE revision=?",
                                (json.dumps(blanked(json.loads(r["data"])), ensure_ascii=False), r["revision"]),
                            )
                report["moved"] += 1
            except Exception as error:  # noqa: BLE001 - never block startup; plaintext stays as it was
                LOG.error("plan %s: BMC credential migration failed (%s); will retry", serial, type(error).__name__)
                report["failed"].append(serial)
        if report["moved"]:
            try:
                with self.store.db() as db:
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except OSError:
                pass
        self.scrub_files(report)
        if not self.export():
            report["file_errors"].append("device-plans export")
        return report

    def scrub_files(self, report=None):
        """Overwrite credential-bearing JSON/CSV leftovers with redacted content (idempotent)."""
        report = {"files": 0, "file_errors": []} if report is None else report
        now = time.time()
        directory = self.directory
        targets = []
        for name in ("plan-imports", "bulk-plans"):
            targets += sorted((directory / name).glob("*.json"))
        targets += [directory / "expected-machines.json", directory / "device-plans.json"]
        for path in targets:
            try:
                if not path.is_file():
                    continue
                text = path.read_text()
                if "password" not in text:
                    continue
                value = json.loads(text)
                if (
                    isinstance(value, dict)
                    and value.get("status") == "preview"
                    and value.get("expires", 0) > now
                    and not http_mode(self.adapter)
                ):
                    continue  # unexpired NICo-mode preview still needs its body; <= 15 minutes
                clean = redact_secrets(value)
                if clean != value:
                    atomic_json(path, clean)
                    report["files"] += 1
            except (OSError, ValueError):
                report["file_errors"].append(path.name)
        for name in ("machines.csv", "machines.planned.csv"):
            path = directory / name
            try:
                if not path.is_file():
                    continue
                rows = list(csv.reader(io.StringIO(path.read_text())))
                if not rows or "bmc_password" not in rows[0]:
                    continue
                column = rows[0].index("bmc_password")
                if not any(len(r) > column and r[column] for r in rows[1:]):
                    continue
                for r in rows[1:]:
                    if len(r) > column:
                        r[column] = ""
                stream = io.StringIO()
                csv.writer(stream, lineterminator="\r\n").writerows(rows)
                atomic_text(path, stream.getvalue())
                report["files"] += 1
            except (OSError, ValueError):
                report["file_errors"].append(path.name)
        return report

    def export(self):
        try:
            with self.store.db() as db:
                records = [
                    json.loads(r["data"])
                    for r in db.execute("SELECT data FROM device_plans ORDER BY serial")
                ]
            # Exports are for review/hand-off, not a credential store: passwords are emptied.
            records = [redacted_record(r) for r in records]
            atomic_json(
                self.directory / "device-plans.json",
                {"plans": records, "redacted_fields": ["bmc_password"]},
            )
            from pxeye.domain.machines import CSV_FIELDS

            stream = io.StringIO()
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
            writer.writeheader()
            for record in records:
                row = record["machine"]
                writer.writerow(
                    {
                        k: json.dumps(row[k], ensure_ascii=False)
                        if isinstance(row.get(k), (dict, list, bool))
                        else row.get(k, "")
                        for k in CSV_FIELDS
                    }
                )
            target = self.directory / "machines.planned.csv"
            atomic_text(target, stream.getvalue())
            return True
        except OSError:
            return False

    def preview_csv(self, text, owner):
        from pxeye.domain.csv import convert

        if not isinstance(text, str) or len(text.encode()) > 1024 * 1024:
            raise ValueError("CSV 最大 1 MiB。")
        incoming = convert(io.StringIO(text.lstrip("\ufeff")))["expected_machines"]
        with self.store.db() as db:
            records = plan_records(self.adapter, db)
        bodies, rows = [], []
        for machine in incoming:
            serial = machine["chassis_serial_number"]
            old = records.get(serial)
            body = {
                "id": old["machine"]["id"] if old else None,
                "revision": digest(old) if old else "",
                "machine": machine,
                "intent": (old or {}).get("intent", {}),
            }
            # The internal credential reference is preserved; it is never accepted from CSV.
            body["intent"] = {
                k: v for k, v in body["intent"].items() if k not in ("serial", "login_ref")
            }
            serial, record = self.prepare(body, records)
            records[serial] = record
            bodies.append(body)
            rows.append(
                public_machine(record["machine"]) | {"operation": "update" if old else "create"}
            )
        self.validate_conflicts(records)
        key = uuid.uuid4().hex
        atomic_json(
            self.directory / "plan-imports" / (key + ".json"),
            {
                "owner": owner,
                "expires": time.time() + 900,
                # HTTP mode never keeps a credential, not even in the pending preview file.
                "bodies": [dict(b, machine=redact_secrets(b["machine"])) for b in bodies]
                if http_mode(self.adapter)
                else bodies,
                "status": "preview",
            },
        )
        return {
            "preview_id": key,
            "rows": rows,
            "counts": {k: sum(r["operation"] == k for r in rows) for k in ("create", "update")},
        }

    def import_csv(self, key, owner):
        if (
            not isinstance(key, str)
            or not all(c in "0123456789abcdef" for c in key)
            or len(key) != 32
        ):
            raise ValueError("导入预览无效。")
        path = self.directory / "plan-imports" / (key + ".json")
        preview = json.loads(path.read_text())
        if (
            preview["owner"] != owner
            or preview["expires"] < time.time()
            or preview["status"] != "preview"
        ):
            raise ValueError("导入预览已失效，请重新预览。")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            records = plan_records(self.adapter, db)
            prepared = [self.prepare(body, records) for body in preview["bodies"]]
            was_local = {s for s, r in records.items() if r.get("source") == "local"}
            records.update(prepared)
            self.validate_conflicts(records)
            from pxeye.installation import local_inventory

            for serial, record in prepared:
                # HTTP mode: a device in the local inventory stays "local" (credential-free).
                record["source"] = (
                    "local"
                    if http_mode(self.adapter)
                    and (serial in was_local or local_inventory.get(self.adapter, serial))
                    else "csv"
                )
                for value in record.get("inventory_sources", {}).values():
                    if value.get("source") == "manual":
                        value["source"] = "csv"
                self.put(db, serial, record)
        preview["status"] = "saved"
        preview["bodies"] = [dict(b, machine=redact_secrets(b["machine"])) for b in preview["bodies"]]
        atomic_json(path, preview)
        return {"status": "saved", "count": len(prepared), "exported": self.export()}

    def synchronization_state(self, serial, scope="hardware"):
        record = self.get(serial)
        path = (
            self.directory
            / "plan-sync"
            / (digest({"serial": serial, "revision": digest(record), "scope": scope}) + ".json")
        )
        return json.loads(path.read_text()).get("status") if path.exists() else "new"

    def synchronize(self, serial, scope="hardware"):
        """Called after execution confirmation. Preserve fields outside the requested scope."""
        if install_mode.snapshot(self.adapter)["mode"] == "http":
            return  # local plan is the source of truth; no NICo expected-machine write
        record = self.get(serial)
        if not record:
            return
        planned = validate_machine(record["machine"], draft=scope == "bmc")
        rows = self.resources.inventory()
        actual = next((r for r in rows if r["chassis_serial_number"] == serial), None)
        if actual and actual["id"] != planned["id"]:
            raise ValueError("NICo身份与规划绑定不同，停止同步。")
        if scope == "bmc":
            if not actual:
                raise ValueError("BMC改址须先完成NICo身份登记。")
            target = copy.deepcopy(actual)
            for key in ("bmc_ip_address", "bmc_ip_allocation", "bmc_username", "bmc_password"):
                target[key] = planned.get(key)
            target["interfaces"] = [
                n for n in actual.get("interfaces", []) if n.get("role") != "host_bmc"
            ] + [n for n in planned.get("interfaces", []) if n.get("role") == "host_bmc"]
        else:
            target = planned
            if actual and use_current_bmc(serial):
                for key in (
                    "bmc_ip_address",
                    "bmc_ip_allocation",
                    "bmc_username",
                    "bmc_password",
                    "bmc_retain_credentials",
                ):
                    if key in actual:
                        target[key] = actual[key]
                    else:
                        target.pop(key, None)
                target["interfaces"] = [
                    n for n in target.get("interfaces", []) if n.get("role") != "host_bmc"
                ] + [n for n in actual.get("interfaces", []) if n.get("role") == "host_bmc"]
        if actual and "default_pause_ingestion_and_poweron" in actual:
            target["default_pause_ingestion_and_poweron"] = actual[
                "default_pause_ingestion_and_poweron"
            ]
        if actual and confirms_fields(actual, target):
            return
        path = (
            self.directory
            / "plan-sync"
            / (digest({"serial": serial, "revision": digest(record), "scope": scope}) + ".json")
        )
        previous = json.loads(path.read_text()) if path.exists() else {}
        if previous.get("status") in ("requesting", "needs_attention"):
            raise ValueError("上次NICo声明同步结果待核对，不自动重放。")
        atomic_json(
            path,
            {"status": "requesting", "serial": serial, "revision": digest(record), "scope": scope},
        )
        try:
            if actual:
                patch = machine_rpc(target)
                patch.pop("server_name", None)
                mask = [
                    k
                    for k in patch
                    if k not in ("id", "bmc_mac_address", "metadata", "host_lifecycle_profile")
                ]
                if scope == "bmc":
                    mask = [
                        "bmc_ip_address",
                        "bmc_ip_allocation",
                        "bmc_username",
                        "bmc_password",
                        "host_nics",
                    ]
                    patch = {k: v for k, v in patch.items() if k in mask or k == "id"}
                mask += ["metadata." + k for k in patch.get("metadata", {})]
                mask += [
                    "host_lifecycle_profile." + k for k in patch.get("host_lifecycle_profile", {})
                ]
                self.adapter.rpc(
                    "PatchExpectedMachines",
                    {"patches": [{"expected_machine": patch, "update_mask": {"paths": mask}}]},
                )
            else:
                result = self.adapter.rpc(
                    "CreateExpectedMachines",
                    {
                        "expected_machines": {"expected_machines": [machine_rpc(target)]},
                        "accept_partial_results": False,
                    },
                )
                if not result.get("results") or not all(
                    r.get("success") for r in result["results"]
                ):
                    raise RuntimeError("NICo身份登记尚未确认成功。")
            readback = next(
                (r for r in self.resources.inventory() if r["chassis_serial_number"] == serial),
                None,
            )
            if not readback or not confirms_fields(readback, target):
                raise RuntimeError("NICo声明读回尚未核对通过。")
            atomic_json(
                path,
                {
                    "status": "verified",
                    "serial": serial,
                    "revision": digest(record),
                    "scope": scope,
                },
            )
        except Exception as error:
            atomic_json(
                path,
                {
                    "status": "not_sent"
                    if getattr(error, "request_not_sent", False)
                    else "needs_attention",
                    "serial": serial,
                    "revision": digest(record),
                    "scope": scope,
                },
            )
            raise


def re_full_id(value):
    return len(value) == 32 and all(c in "0123456789abcdef" for c in value)
