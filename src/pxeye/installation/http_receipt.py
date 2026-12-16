"""``receipt["mode_evidence"]`` for HTTP-mode tasks. Never contains token or key values."""

import re

from pxeye.common import digest

URI_CLAIM = re.compile(r"(/t/)[^/]+(/)")


def redact_uri(uri):
    """Claim path segment hidden; host and file name kept."""
    return URI_CLAIM.sub(r"\1<claim>\2", str(uri or ""))


def evidence(task, device=None):
    http = task.get("http") or {}
    boots = [
        {"uri": redact_uri(b.get("uri")), "readback": b.get("readback"), "at": b.get("at"),
         "purpose": b.get("purpose")}
        for b in http.get("boots", [])
    ]
    gate = http.get("gate") or {}
    return {
        "mode": "http",
        "install_mode_revision": task.get("install_mode_revision"),
        "http": {
            "state": http.get("state"),
            "profile": http.get("profile"),
            "attempt": http.get("attempt"),
            "snapshot_sha256": http.get("snapshot_sha256"),
            "bios": http.get("bios"),
            "boots": boots,
            "power": http.get("power", []),
            "claim": {
                k: (http.get("claim") or {}).get(k) for k in ("ref", "bound_ip", "bound_at")
            },
            "seed": {
                "sha256": task.get("user_data_sha256"),
                "overlay": http.get("seed_overlay"),
            },
            "events": http.get("events_summary", {}),
            "iso_param": http.get("iso_param"),
            "iso_fallback": http.get("iso_fallback"),
            "gate": {
                "authorized_at": gate.get("authorized_at"),
                "disk_serial": gate.get("disk_serial"),
                "seed_sha256": gate.get("seed_sha256"),
                "state": gate.get("state"),
            },
            "materials": task.get("material_verification"),
            "restore": http.get("restore"),
            "close_wait": http.get("close_wait"),
            "reinstall": {
                "allow_reinstall": bool(task.get("allow_reinstall")),
                "confirmation": task.get("reinstall_confirmation"),
                "judgement": {k: v for k, v in (http.get("reinstall") or {}).items() if k != "at"},
            },
            "nico_writes": 0,
            "action_ledger": http.get("ledger_ids", []),
            "digest": digest(
                {k: http.get(k) for k in ("snapshot_sha256", "bios", "power", "gate_state")}
            ),
        },
    }


def status(task, ledger):
    """Operator view of an HTTP task: no token, key or claim secret."""
    http = task.get("http") or {}
    keep = ("state", "profile", "attempt", "preflight", "snapshot", "snapshot_sha256", "bios",
            "power", "events_summary", "gate", "restore", "first_boot_miss", "hdd_once",
            "seed_overlay", "iso_param", "iso_fallback", "reinstall", "close_wait")
    return {
        "task_id": task["id"],
        "install_mode": task.get("install_mode"),
        "install_mode_revision": task.get("install_mode_revision"),
        "status": task.get("status"),
        "stage": task.get("stage"),
        "http": {k: http.get(k) for k in keep if k in http}
        | {"boots": [dict(b, uri=redact_uri(b.get("uri"))) for b in http.get("boots", [])]},
        "actions": [
            {k: row.get(k) for k in ("id", "action_type", "purpose", "state", "ts", "flags")}
            for row in ledger
        ],
    }
