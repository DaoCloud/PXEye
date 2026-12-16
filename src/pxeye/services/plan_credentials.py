"""BMC credentials of NICo-mode device plans, kept out of the plan rows.

``device_plans`` / ``device_plan_versions`` rows store every ``*password*`` machine field as
``""``.  The real values live in one 0600 file per serial under ``config/plan-credentials/``
(reference = ``sha256(serial).json``)::

    {"current": {"bmc_password": "..."},          # value for the current plan row
     "versions": {"<revision>": {"bmc_password": "..."}}}   # value frozen with each plan version

Hydration puts the values back in memory only (``DevicePlans.get`` / ``plan_records``), so every
reader and every revision digest sees the same record as before the move.  HTTP boot mode never
reads this store: it uses the local inventory's own 0600 credential file.  There is no encryption
and no external key service: confidentiality is file permissions, like the local inventory.
"""

import json
import logging
import threading

from pxeye.common import atomic_json, sha

LOG = logging.getLogger("pxeye.plan_credentials")
LOCK = threading.RLock()


def password_keys(machine):
    return [
        k
        for k, v in (machine or {}).items()
        if isinstance(k, str) and "password" in k.lower() and isinstance(v, str)
    ]


def secret_fields(machine):
    """Non-empty top-level password values of a machine record."""
    return {k: machine[k] for k in password_keys(machine) if machine[k]}


def blanked(record):
    """Copy of a plan record with top-level machine password values emptied (keys are kept)."""
    machine = record.get("machine")
    if not isinstance(machine, dict) or not secret_fields(machine):
        return record
    return dict(record, machine={k: "" if k in password_keys(machine) else v for k, v in machine.items()})


class PlanCredentials:
    def __init__(self, adapter):
        self.directory = adapter.data / "config" / "plan-credentials"

    def path(self, serial):
        return self.directory / (sha(serial) + ".json")

    def read(self, serial):
        """Stored structure; ``{}`` when absent.  Raises ``OSError``/``ValueError`` if unreadable."""
        try:
            data = json.loads(self.path(serial).read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError("plan credential file is malformed")
        return data

    def write(self, serial, *, current=None, versions=None):
        """Merge and persist (atomic, 0600, fsync), then read back; raises on any failure."""
        with LOCK:
            data = self.read(serial)
            if current is not None:
                data["current"] = current
            if versions:
                data.setdefault("versions", {}).update(versions)
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.directory.chmod(0o700)
            path = self.path(serial)
            atomic_json(path, data)
            path.chmod(0o600)
            if self.read(serial) != data:
                raise OSError("plan credential file did not read back")

    def hydrate(self, serial, record, revision=None):
        """Record with empty password fields filled from the store (in memory only).

        ``revision`` selects a frozen version's own value; without it the current value is used.
        Unreadable storage leaves the fields empty (callers then fail as "credential missing")."""
        machine = (record or {}).get("machine")
        if not isinstance(machine, dict):
            return record
        empty = [k for k in password_keys(machine) if not machine[k]]
        if not empty:
            return record
        try:
            data = self.read(serial)
        except (OSError, ValueError):
            LOG.error("BMC credential file for plan %s is unreadable", serial)
            return record
        stored = (data.get("versions") or {}).get(revision) if revision else data.get("current")
        stored = stored or {}
        filled = {k: stored[k] for k in empty if stored.get(k)}
        if not filled:
            return record
        return dict(record, machine=dict(machine, **filled))
