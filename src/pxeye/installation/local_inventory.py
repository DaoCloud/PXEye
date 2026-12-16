"""PXEye-local device inventory for the HTTP install mode (no NICo expected machines).

Records live under ``data/config/local-inventory/<sha(serial)>.json``.  They carry the
identity needed to reach and verify a BMC, never a password: the BMC credential is a
reference to a mounted secret file (``bmc_credential_file``).  ``Adapter.credentials``
already resolves that reference, so a local device dict is usable by the Redfish helpers.

Limitation: this is a minimal file store, not the planned ``device_plans`` ``source="local"``
rows; the S4 seams in ``Resources.inventory`` / ``apply_import`` are not rewired to it.
"""

import json
import time
from pathlib import Path

from pxeye.clients.redfish import valid_path
from pxeye.common import atomic_json, sha
from pxeye.services import install_mode

REQUIRED = ("serial", "bmc_ip", "bmc_mac", "bmc_credential_file")
OPTIONAL = (
    "model", "disk_serial", "boot_mac", "redfish_system", "management_ip", "prefixlen",
    "gateway", "architecture", "hostname", "ssh_user", "profile", "first_install_profile",
    "os_id", "bmc_accept_self_signed", "login_mode", "login_ref", "disk_wwn", "timezone",
    "manufacturer", "host_macs", "registered_at", "registered_by",
)
# Fields the operator page may see; never the credential file reference.
PUBLIC = (
    "serial", "model", "manufacturer", "bmc_ip", "bmc_mac", "redfish_system", "architecture",
    "host_macs", "registered_at", "registered_by", "updated_at",
)


def directory(adapter):
    return adapter.data / "config" / "local-inventory"


def _path(adapter, serial):
    return directory(adapter) / (sha(serial) + ".json")


def require_native(adapter, what):
    """Raise ``ModeForbidden`` when a NICo-writing flow is used while the site mode is http."""
    if install_mode.snapshot(adapter)["mode"] == "http":
        raise install_mode.ModeForbidden(
            "SITE_MODE_HTTP", "HTTP 引导装机模式下不写入 NICo：" + str(what)
        )


def upsert(adapter, record):
    missing = [k for k in REQUIRED if not record.get(k)]
    if missing:
        raise ValueError("本地设备记录缺少字段：" + ",".join(missing))
    row = {k: record[k] for k in REQUIRED + OPTIONAL if record.get(k) is not None}
    row["bmc_mac"] = row["bmc_mac"].lower()
    row["source"] = "local"
    row["updated_at"] = time.time()
    directory(adapter).mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_json(_path(adapter, row["serial"]), row)
    return row


def get(adapter, serial):
    path = _path(adapter, serial)
    return json.loads(path.read_text()) if path.is_file() else None


def listing(adapter):
    root = directory(adapter)
    return [json.loads(p.read_text()) for p in sorted(root.glob("*.json"))] if root.is_dir() else []


def device(adapter, serial):
    """Execution-device dict for a local record; ``None`` when not registered locally."""
    row = get(adapter, serial)
    if not row:
        return None
    return dict(row, credential_source="file")


def public(row):
    """Operator-visible view of a record: identity and addresses only, no credential reference."""
    return {k: row.get(k) for k in PUBLIC}


def credential_file(adapter, serial):
    return directory(adapter) / "credentials" / (sha(serial) + ".json")


def check_system_path(proof):
    path = proof.get("system_path")
    if not (valid_path(path) and path.startswith("/redfish/v1/Systems/") and path.count("/") == 4):
        raise ValueError(
            "未识别到唯一的物理主机 Redfish System 路径（设备 %s）；不使用默认 System_0。"
            "请重新验证身份后再登记。" % proof.get("serial", "")
        )


def save(adapter, candidate, proof, actor):
    """Write one record plus its 0600 credential file; nothing is sent to NICo or the BMC.

    ``proof`` carries the identity read in this session (``serial``, ``system_path``,
    ``credentials`` and optional ``model``/``manufacturer``/``architecture``/``host_macs``).  A record
    that already exists keeps its optional planning fields unless the new proof supplies them.
    """
    check_system_path(proof)
    credential = proof.get("credentials") or {}
    if not credential.get("username") or not credential.get("password"):
        raise ValueError("缺少本会话读取身份时使用的 BMC 凭据。")
    serial = proof["serial"]
    old = get(adapter, serial) or {}
    secret = credential_file(adapter, serial)
    atomic_json(secret, {"username": credential["username"], "password": credential["password"]})
    secret.chmod(0o600)
    row = {k: old[k] for k in OPTIONAL if k in old}
    row.update(
        serial=serial,
        bmc_ip=candidate["bmc_ip"],
        bmc_mac=candidate["bmc_mac"],
        bmc_credential_file=str(secret),
        model=proof.get("model"),
        manufacturer=proof.get("manufacturer"),
        architecture=proof.get("architecture") or old.get("architecture"),
        host_macs=proof.get("host_macs"),
        redfish_system=proof["system_path"],
        bmc_accept_self_signed=True,
        registered_at=time.time(),
        registered_by=actor,
    )
    return upsert(adapter, row)


def remove(adapter, serial):
    """Delete the record and its credential file (only a file inside our own credentials dir)."""
    row = get(adapter, serial)
    if not row:
        return False
    secret = Path(row.get("bmc_credential_file") or "")
    try:
        inside = secret.resolve().parent == (directory(adapter) / "credentials").resolve()
    except OSError:
        inside = False
    _path(adapter, serial).unlink(missing_ok=True)
    if inside:
        secret.unlink(missing_ok=True)
    return True


def enroll_candidates(adapter, plans, actor):
    """Local counterpart of the NICo enrolment: ``plans`` are ``(candidate, proof)`` pairs.

    The BMC credential goes to a 0600 file under the data directory; the record keeps only its
    absolute path (``Adapter.credentials`` joins it onto the secrets dir, and an absolute path
    wins).  Nothing is written to NICo.
    """
    for _, proof in plans:
        check_system_path(proof)
    results = []
    for candidate, proof in plans:
        save(adapter, candidate, proof, actor)
        results.append(proof["serial"])
    return results
