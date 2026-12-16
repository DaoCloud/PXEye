"""Operator registration of servers into the PXEye-local inventory (HTTP install mode only).

The identity is read from the BMC with GET requests only (``device_identity.read_local_identity``
goes through ``Adapter.redfish_read``).  The BMC credential typed by the operator lives in server
memory for ``PROOF_TTL`` seconds between "read" and "register"; on registration it is written to
a 0600 file by ``local_inventory`` and is never returned by any response, event or log line.

Everything here refuses to run while the site is in NICo mode (409 ``SITE_MODE_NICO``) and never
talks to NICo.
"""

import ipaddress
import json
import os
import re
import threading
import time
import uuid

from pxeye.clients.errors import RedfishRequestError
from pxeye.installation import local_inventory
from pxeye.services import install_mode
from pxeye.services.device_identity import read_local_identity
from pxeye.services.device_plans import DevicePlans

PROOF_TTL = 900
MAX_PROOFS = 32
USERNAME_MAX, PASSWORD_MAX = 64, 128
SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")


def forbidden(code, message):
    return install_mode.ModeForbidden(code, message)


def clean_text(value, label, limit):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= limit
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValueError("%s需为 1–%d 个字符，且不含控制字符。" % (label, limit))
    return value


class LocalRegistry:
    def __init__(self, adapter, resources, store):
        self.adapter, self.resources, self.store = adapter, resources, store
        self.lock = threading.Lock()
        self.proofs = {}  # proof id -> identity + credential; memory only, never persisted

    # ---- guards --------------------------------------------------------------------------
    def require_http(self):
        if install_mode.snapshot(self.adapter)["mode"] != "http":
            raise forbidden(
                "SITE_MODE_NICO",
                "设备登记仅用于 HTTP 引导装机模式；当前站点为 NICo 原生装机模式。",
            )

    @staticmethod
    def bmc_address(value):
        try:
            ip = ipaddress.IPv4Address(value.strip() if isinstance(value, str) else value)
        except ValueError:
            raise ValueError("BMC 地址需为 IPv4 地址。") from None
        if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_reserved:
            raise ValueError("BMC 地址不能是未指定、回环、组播或保留地址。")
        return str(ip)

    @staticmethod
    def unreachable_message(address, error):
        """Operator-readable reason for a failed BMC read; never contains credentials or raw errors."""
        if error.status in (401, 403):
            return "BMC 认证失败（HTTP %s）：请核对 BMC 用户名和口令。" % error.status
        if error.status:
            return "BMC %s 返回 HTTP %s，无法读取设备身份。" % (address, error.status)
        reasons = {
            "timeout": "连接超时",
            "refused": "连接被拒绝",
            "unreachable": "网络不可达或主机无响应",
            "tls": "TLS 握手失败",
            "reset": "连接被对端重置",
        }
        return "无法连接 BMC %s：%s。" % (address, reasons.get(error.reason, "读取失败"))

    def audit(self, event, actor, **fields):
        """One JSON line on stdout and in a 0600 audit file; identity and addresses, no secrets."""
        entry = {"at": time.time(), "event": event, "actor": actor, **fields}
        line = json.dumps(entry, ensure_ascii=False)
        print(line, flush=True)
        try:
            path = self.adapter.data / "config" / "local-inventory-audit.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as output:
                output.write(line + "\n")
        except OSError:
            pass

    # ---- proofs --------------------------------------------------------------------------
    def _purge(self):
        now = time.time()
        for key in [k for k, p in self.proofs.items() if p["expires_at"] < now]:
            self.proofs.pop(key)["credentials"] = None

    def _proof(self, key, owner):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
            raise ValueError("请先读取设备信息。")
        with self.lock:
            self._purge()
            proof = self.proofs.get(key)
        if not proof or proof["owner"] != owner:
            raise ValueError("设备信息已过期或不属于当前会话，请重新读取。")
        return proof

    # ---- read ----------------------------------------------------------------------------
    def _plan_summary(self, serial):
        plans = DevicePlans(self.adapter, self.resources)
        record = plans.get(serial, current=True)
        if not record:
            return {"exists": False, "saved": False, "missing": []}
        try:
            missing = plans.public(serial).get("planning_missing", [])
        except (ValueError, OSError):
            missing = []
        return {"exists": True, "saved": record.get("saved_at", 0) != 0, "missing": missing}

    def view(self):
        self.require_http()
        devices = []
        for row in local_inventory.listing(self.adapter):
            task = self.store.active(row["serial"])
            devices.append(
                local_inventory.public(row)
                | {
                    "plan": self._plan_summary(row["serial"]),
                    "active_task": {"id": task["id"], "status": task["status"]} if task else None,
                }
            )
        return {"install_mode": "http", "devices": devices, "observed_at": time.time()}

    def _conflicts(self, serial, bmc_ip, bmc_macs):
        for row in local_inventory.listing(self.adapter):
            if row["serial"] == serial:
                continue
            if row.get("bmc_ip") == bmc_ip:
                return row["serial"], "BMC 地址"
            if row.get("bmc_mac") in bmc_macs:
                return row["serial"], "BMC MAC"
        return None

    def identify(self, body, owner):
        self.require_http()
        required = {"bmc_ip", "username", "password"}
        if set(body) - required - {"expected_serial"} or not required <= set(body):
            raise ValueError("请提供 BMC 地址、用户名和口令。")
        address = self.bmc_address(body["bmc_ip"])
        username = clean_text(body["username"], "用户名", USERNAME_MAX)
        password = clean_text(body["password"], "口令", PASSWORD_MAX)
        expected = body.get("expected_serial") or ""
        if expected and (not isinstance(expected, str) or not SERIAL.fullmatch(expected.strip())):
            raise ValueError("预期序列号格式无效。")
        credential = {"username": username, "password": password}
        try:
            identity = read_local_identity(
                self.adapter, address, credential, expected_serial=expected.strip() or None
            )
        except RedfishRequestError as error:
            raise ValueError(self.unreachable_message(address, error)) from None
        except (ValueError, RuntimeError, OSError) as error:
            message = str(error).replace(password, "[已隐藏]")
            if isinstance(error, ValueError):
                raise ValueError(message) from None
            raise RuntimeError(message) from None
        serial = identity["serial"]
        key = uuid.uuid4().hex
        proof = {
            "owner": owner,
            "expires_at": time.time() + PROOF_TTL,
            "credentials": credential,
            "bmc_ip": address,
            "serial": serial,
            "system_path": identity["system_path"],
            "model": identity.get("model"),
            "manufacturer": identity.get("manufacturer"),
            "architecture": identity.get("architecture"),
            "nics": identity["nics"],
            "bmc_mac_candidates": identity["bmc_mac_candidates"],
        }
        with self.lock:
            self._purge()
            if len(self.proofs) >= MAX_PROOFS:
                oldest = min(self.proofs, key=lambda k: self.proofs[k]["expires_at"])
                self.proofs.pop(oldest)["credentials"] = None
            self.proofs[key] = proof
        existing = local_inventory.get(self.adapter, serial)
        task = self.store.active(serial)
        conflict = self._conflicts(serial, address, set(identity["bmc_mac_candidates"]))
        return {
            "proof_id": key,
            "expires_at": proof["expires_at"],
            "identity": {
                "serial": serial,
                "model": proof["model"],
                "manufacturer": proof["manufacturer"],
                "system_path": proof["system_path"],
                "bmc_ip": address,
                "bmc_mac": identity["bmc_mac_candidates"][0]
                if len(identity["bmc_mac_candidates"]) == 1
                else None,
                "bmc_mac_candidates": identity["bmc_mac_candidates"],
                "host_nics": [
                    {k: n.get(k) for k in ("mac_address", "name", "model", "vendor", "pci_address")}
                    for n in identity["nics"]
                ],
                "power_state": identity.get("power_state"),
                "architecture": proof["architecture"],
                "cpu_models": identity.get("cpu_models", []),
            },
            "existing": {
                "registered": bool(existing),
                "registered_at": (existing or {}).get("registered_at"),
                "active_task": {"id": task["id"], "status": task["status"]} if task else None,
                "plan": self._plan_summary(serial),
            },
            "conflict": {"serial": conflict[0], "field": conflict[1]} if conflict else None,
        }

    # ---- write ---------------------------------------------------------------------------
    def register(self, body, owner, actor):
        """Caller holds the coordinator's worker lock (no task is being created concurrently)."""
        self.require_http()
        if (
            set(body) - {"proof_id", "bmc_mac", "overwrite", "confirm"}
            or body.get("confirm") is not True
            or "proof_id" not in body
        ):
            raise ValueError("请核对读取到的设备身份并确认登记。")
        overwrite = body.get("overwrite", False)
        if not isinstance(overwrite, bool):
            raise ValueError("覆盖确认字段无效。")
        proof = self._proof(body["proof_id"], owner)
        serial, candidates = proof["serial"], proof["bmc_mac_candidates"]
        chosen = body.get("bmc_mac")
        if len(candidates) == 1:
            mac = candidates[0]
            if chosen not in (None, "", mac):
                raise ValueError("所选 BMC MAC 不在读取结果中。")
        else:
            mac = chosen.strip().lower() if isinstance(chosen, str) else ""
            if mac not in candidates:
                raise ValueError("BMC 报告了多个 Manager 网口 MAC，请选择其中一个作为 BMC MAC。")
        existing = local_inventory.get(self.adapter, serial)
        if existing:
            task = self.store.active(serial)
            if task:
                raise forbidden(
                    "LOCAL_INVENTORY_ACTIVE_TASK",
                    "设备 %s 有未结束的任务（%s），不能重新登记；请等待完成或先结束任务。"
                    % (serial, task["id"]),
                )
            if not overwrite:
                raise forbidden(
                    "LOCAL_INVENTORY_EXISTS",
                    "设备 %s 已登记；如需用本次读取结果覆盖，请勾选覆盖确认。" % serial,
                )
        conflict = self._conflicts(serial, proof["bmc_ip"], {mac})
        if conflict:
            raise forbidden(
                "LOCAL_INVENTORY_BMC_CONFLICT",
                "%s 已被另一台设备（序列号 %s）登记，不能重复使用。" % (conflict[1], conflict[0]),
            )
        record = {"serial": serial, "bmc_ip": proof["bmc_ip"], "bmc_mac": mac}
        nics = [n for n in proof["nics"] if n["mac_address"].lower() != mac]
        # Plan first: a MAC/IP clash with another device's plan must stop before anything is written.
        draft = DevicePlans(self.adapter, self.resources).create_local_draft(record, nics)
        local_inventory.save(
            self.adapter,
            {"bmc_ip": proof["bmc_ip"], "bmc_mac": mac},
            {
                "serial": serial,
                "system_path": proof["system_path"],
                "credentials": proof["credentials"],
                "model": proof["model"],
                "manufacturer": proof["manufacturer"],
                "architecture": proof["architecture"],
                "host_macs": [n["mac_address"].lower() for n in nics],
            },
            actor,
        )
        with self.lock:
            self.proofs.pop(body["proof_id"], None)
        proof["credentials"] = None
        warnings = []
        if draft == "kept":
            plan = DevicePlans(self.adapter, self.resources).get(serial, current=True)
            warnings.append("该设备已有设备规划，已保留不覆盖。")
            if plan and plan["machine"]["bmc_mac_address"].lower() != mac:
                warnings.append("已有规划中的 BMC MAC 与本次读取不同，请在设备规划中核对。")
        self.audit(
            "local_inventory_register",
            actor,
            serial=serial,
            bmc_ip=proof["bmc_ip"],
            bmc_mac=mac,
            overwritten=bool(existing),
            plan_draft=draft,
        )
        return {
            "status": "registered",
            "serial": serial,
            "overwritten": bool(existing),
            "plan_draft": draft,
            "warnings": warnings,
            "device": local_inventory.public(local_inventory.get(self.adapter, serial)),
            "detail": "已登记到本地设备清单；未写入 NICo。"
            + (
                "已生成设备规划草稿，请到「设备管理 → 纳管设备 → 系统配置」补全。"
                if draft == "created"
                else ""
            ),
        }

    def remove(self, body, owner, actor):
        self.require_http()
        if set(body) != {"serial", "confirm_serial"}:
            raise ValueError("请提供设备序列号并输入序列号确认。")
        serial = body["serial"]
        if not isinstance(serial, str) or not SERIAL.fullmatch(serial):
            raise ValueError("设备序列号无效。")
        if body["confirm_serial"] != serial:
            raise ValueError("输入的序列号与设备不一致，未删除。")
        if not local_inventory.get(self.adapter, serial):
            raise ValueError("设备未登记。")
        task = self.store.active(serial)
        if task:
            raise forbidden(
                "LOCAL_INVENTORY_ACTIVE_TASK",
                "设备 %s 有未结束的任务（%s），不能删除登记。" % (serial, task["id"]),
            )
        local_inventory.remove(self.adapter, serial)
        plan = DevicePlans(self.adapter, self.resources).get(serial, current=True)
        self.audit("local_inventory_remove", actor, serial=serial, plan_kept=bool(plan))
        return {
            "status": "removed",
            "serial": serial,
            "plan_kept": bool(plan),
            "detail": "已删除本地登记和 BMC 凭据文件。"
            + ("设备规划未改动，仍保留在设备管理中；重新登记后可继续使用。" if plan else ""),
        }
