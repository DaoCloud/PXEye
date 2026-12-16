"""Record-before-execute gateway for externally visible writes.

``ActionGateway.execute(task_id, action, params, send, *, actor=None, grant=None,
max_attempts=None, readback=None, resolve=None)`` records an ``intended`` ledger row (committed before
the write), marks ``sent``, runs the caller's single ``send()`` and records the outcome.
A raised ``send`` is classified by ``classify_failure``: a provable non-send (``NotSent``,
``request_not_sent``, ``result_unknown=False``, BMC 4xx refusal, local validation errors) ends
as ``failed_not_sent`` and frees the key; anything else ends ``unknown`` and is never replayed
here.  An ``unknown`` row blocks later writes of the same (task, device, action) until it is
resolved: by the caller's ``resolve(row) -> True|False|None`` read-back on the next call, or by
an operator through ``resolve_unknown``.

Enforcement (``config["action_gateway"]["enforce"]``): ``off`` | ``audit`` (default) | ``on``.
In ``audit`` a missing grant or a mode-forbidden action is recorded (``ungated_write`` /
``would_deny``) and still executed.  Hard rules apply in every mode: permanently denied
actions, ``forbid_site_explorer``, ``require_explicit_mode``, unreadable site mode, and
replay of an unresolved ledger row.

Ledger states: denied | intended | sent | confirmed | failed_not_sent | unknown |
ungated_write.  Secrets never reach the ledger: params are redacted and only hashed.
"""

import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from pxeye.clients import action_guard
from pxeye.clients.errors import CoreConnectionError
from pxeye.services import install_mode as modes

# action -> (risk S/A/B, allowed in nico, allowed in http); "o" = controlled (needs grant).
ACTIONS = {
    "BMC_POWER_RESET": ("A", True, True),
    "NICO_MACHINE_REBOOT": ("A", True, False),
    "NICO_INSTANCE_REBOOT": ("S", True, False),
    "HOST_OS_REBOOT": ("A", True, True),
    "BMC_BOOT_WRITE": ("A", True, True),
    "BMC_MANAGER_RESET": ("A", True, True),
    "BMC_NETWORK_SET": ("A", True, True),
    "NICO_ALLOCATE": ("S", True, False),
    "NICO_RELEASE": ("S", True, False),
    "NICO_INSTANCE_CONFIG": ("S", True, False),
    "NICO_ALLOW_INGESTION": ("S", True, False),
    "NICO_EXPECTED_WRITE": ("S", True, False),
    "NICO_HOST_BOOT_INTENT": ("A", True, False),
    "NICO_IPAM_WRITE": ("B", True, False),
    "NICO_CATALOG_WRITE": ("B", True, False),
    "NICO_SITE_CREDENTIAL_INIT": ("S", True, False),
    "SITE_EXPLORER_CONFIG": ("S", True, False),
    "SITE_NETWORK_APPLY": ("A", True, True),
    "NICO_DEPLOY": ("S", True, True),
    # Reserved for the HTTP pipeline.
    "HTTP_BIOS_WRITE": ("A", False, True),
    "HTTP_BOOT_URI_SET": ("A", False, True),
    "HTTP_BOOT_OVERRIDE_CLEAR": ("A", False, True),
    "HTTP_INSTALL_ARM": ("S", False, True),
    "FUSE_RESET": ("A", True, True),
}
# Never allowed through PXEye (04 section 5.2); PXEye has no caller for these.
DENIED = {
    "SETDYNAMICCONFIG": "SetDynamicConfig",
    "ADMINFORCEDELETEMACHINE": "AdminForceDeleteMachine",
    "BMC_POWER_CYCLE": "BMC_POWER_CYCLE",
    "BMC_POWER_OFF": "BMC_POWER_OFF",
}
ENFORCE_VALUES = ("off", "audit", "on")
SENSITIVE = re.compile(r"pass|secret|token|credential|private|authorization|api[_-]?key|cert", re.I)
UNRESOLVED = ("intended", "sent", "unknown")


class ActionDenied(Exception):
    """The gateway refused the action (HTTP 409)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class ActionUnknown(RuntimeError):
    """The write may have happened but the outcome is not confirmed; do not replay."""


class NotSent(Exception):
    """Raise from ``send`` when the write provably never left (state failed_not_sent)."""


#: HTTP statuses on which a BMC provably did not apply the request.
REJECTED_STATUS = (400, 401, 403, 404, 405, 412, 415, 422)


def classify_failure(error):
    """``"not_sent"`` when the write provably had no effect, otherwise ``"unknown"``.

    Order: an explicit ``result_unknown`` attribute on the exception wins (``True`` unknown,
    ``False`` not sent); then ``NotSent`` / ``request_not_sent`` (transport errors that say so);
    then a BMC refusal status (``REJECTED_STATUS``); then local validation errors
    (``ValueError``/``KeyError``/``TypeError``) and gateway/guard refusals, which are raised
    before anything is sent.  Everything else (timeouts, generic ``RuntimeError``, exit codes,
    readback mismatches) is *unknown*: the write may have happened.
    """
    flag = getattr(error, "result_unknown", None)
    if flag is not None:
        return "unknown" if flag else "not_sent"
    if isinstance(error, NotSent) or getattr(error, "request_not_sent", False):
        return "not_sent"
    status = getattr(error, "status", None)
    if isinstance(status, int) and status in REJECTED_STATUS:
        return "not_sent"
    if isinstance(
        error,
        (ValueError, KeyError, TypeError, ActionDenied, action_guard.UngatedWrite, CoreConnectionError),
    ):
        return "not_sent"
    return "unknown"


@dataclass
class ActionResult:
    state: str
    ledger_id: str
    value: Any = None
    replayed: bool = False
    flags: list = field(default_factory=list)


def normalize_action(action):
    """Canonical upper-case action type; raises ``ValueError`` for unknown names."""
    name = re.sub(r"[\s-]+", "_", str(action or "").strip()).upper()
    if name in DENIED or name.replace("_", "") in DENIED:
        return name
    if name not in ACTIONS:
        raise ValueError("未知的动作类型：%s" % str(action)[:60])
    return name


def action_category(action_type):
    risk, nico, http = ACTIONS[action_type]
    return {"risk": risk, "nico": nico, "http": http}


def redact(value):
    if isinstance(value, dict):
        return {
            k: ("***" if SENSITIVE.search(str(k)) else redact(v)) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value if not isinstance(value, str) else value[:200]
    return str(type(value).__name__)


def params_hash(redacted):
    blob = json.dumps(redacted, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def idempotency_key(task_id, action_type, params):
    if params.get("idempotency_key"):
        return str(params["idempotency_key"])
    return ":".join(
        str(x)
        for x in (
            task_id or "-",
            params.get("serial") or "-",
            params.get("purpose") or "-",
            params.get("attempt", 1),
            action_type,
        )
    )


class ActionGateway:
    def __init__(self, adapter, store):
        self.adapter, self.store = adapter, store

    def enforce(self):
        cfg = self.adapter.config.get("action_gateway") or {}
        value = str(cfg.get("enforce", "audit")).lower()
        return value if value in ENFORCE_VALUES else "audit"

    def _mode(self, task_id):
        """Frozen task mode when a task exists, otherwise the live site snapshot."""
        task = self.store.get(task_id) if task_id else None
        snap = modes.snapshot(self.adapter)
        if task and task.get("install_mode"):
            return modes.task_mode(task), task.get("install_mode_revision"), snap
        return snap["mode"], snap["revision"], snap

    def _emit(self, entry):
        print(
            json.dumps(
                {"event": "action_ledger", **{k: entry.get(k) for k in (
                    "id", "task_id", "action_type", "state", "origin", "deny_reason", "install_mode"
                )}}
            ),
            flush=True,
        )

    def record_ungated(self, kind, label):
        """Backstop record for a write that bypassed ``execute`` (transport layer)."""
        if self.enforce() == "off":
            return
        entry = {
            "id": uuid.uuid4().hex,
            "idempotency_key": "ungated:" + uuid.uuid4().hex,
            "action_type": "UNGATED_WRITE",
            "state": "ungated_write",
            "transport": label,
            "ts": time.time(),
        }
        self.store.ledger_begin(entry)
        self._emit(entry)
        if self.enforce() == "on":
            raise action_guard.UngatedWrite("写操作未经动作网关：" + label)

    def _deny(self, entry, code, message):
        entry.update(state="denied", deny_reason=code, finished=time.time())
        self.store.ledger_begin(entry)
        self._emit(entry)
        raise ActionDenied(code, message)

    def execute(
        self, task_id, action, params, send, *, actor=None, grant=None, max_attempts=None,
        readback=None, resolve=None,
    ):
        params = dict(params or {})
        enforce = self.enforce()
        action_type = normalize_action(action)
        redacted = redact(params)
        entry = {
            "id": uuid.uuid4().hex,
            "ts": time.time(),
            "task_id": task_id,
            "serial": params.get("serial"),
            "action_type": action_type,
            "purpose": params.get("purpose"),
            "origin": params.get("origin", "task"),
            "actor": actor,
            "params_redacted": redacted,
            "params_hash": params_hash(redacted),
            "idempotency_key": idempotency_key(task_id, action_type, params),
            "transport": params.get("transport"),
            "enforce": enforce,
            "state": "intended",
            "flags": [],
        }
        if action_type in DENIED or action_type.replace("_", "") in DENIED:
            entry["action_type"] = action_type
            self._deny(entry, "ACTION_PERMANENTLY_DENIED", "该动作永久禁止经 PXEye 执行。")
        try:
            mode, revision, snap = self._mode(task_id)
        except modes.ModeForbidden as error:
            self._deny(entry, error.code, error.message)
        policy = snap["site_policy"]
        entry.update(install_mode=mode, mode_revision=revision)
        if policy["require_explicit_mode"] and not snap["explicit"]:
            self._deny(entry, "SITE_POLICY", "本站点要求显式设置装机模式，写类动作已拒绝。")
        if action_type == "SITE_EXPLORER_CONFIG" and policy["forbid_site_explorer"]:
            self._deny(entry, "SITE_POLICY", "本站点策略禁止开启站点发现。")
        if enforce == "off":
            return ActionResult("off", entry["id"], send())

        risk, allowed_nico, allowed_http = ACTIONS[action_type]
        entry["risk"] = risk
        if not (allowed_nico if mode == "nico" else allowed_http):
            if enforce == "on":
                self._deny(entry, "SITE_MODE_" + mode.upper(), "当前装机模式下不允许该动作。")
            entry["flags"].append("would_deny_mode")
        if revision and snap["revision"] != revision and task_id and enforce == "on":
            self._deny(entry, "MODE_REVISION_CHANGED", "站点装机模式已变化，请重新检查。")

        grant_record = self._grant(grant, action_type, task_id, revision)
        if grant_record is None:
            if enforce == "on":
                self._deny(entry, "GRANT_REQUIRED", "缺少有效的动作许可。")
            entry["flags"].append("ungated_write")
        else:
            entry["grant_id"] = grant_record["grant_id"]

        if max_attempts is not None and task_id:
            used = self.store.ledger_count(task_id, action_type, params.get("purpose"))
            if used >= max_attempts:
                if enforce == "on":
                    self._deny(entry, "ATTEMPTS_EXHAUSTED", "该动作的重试次数已用尽。")
                entry["flags"].append("would_deny_attempts")

        # Unresolved earlier writes of the same kind for this device stop all replay in
        # http mode or enforce=on; nico+audit only flags them (mode comes from the task
        # freeze, else the site snapshot; an undeterminable mode was already denied above).
        for row in self.store.ledger_unresolved(
            task_id=task_id, serial=entry["serial"], action_type=action_type
        ):
            if resolve is not None and self._auto_resolve(row, resolve):
                continue
            if enforce != "on" and mode != "http":
                # Historical Nico behaviour under audit: record, flag, do not block.
                if "would_deny_unknown" not in entry["flags"]:
                    entry["flags"].append("would_deny_unknown")
                continue
            self._deny(
                entry,
                "ACTION_RESULT_UNKNOWN",
                "此前同类写操作结果未知（%s），不会重放；请先核对设备状态后在动作记录中标记结果。"
                % row["state"],
            )

        saved, created = self.store.ledger_begin(entry)
        if not created:
            if saved["state"] == "confirmed":
                return ActionResult("confirmed", saved["id"], None, replayed=True)
            raise ActionDenied(
                "ACTION_RESULT_UNKNOWN", "同一动作已发出但结果未确认，不会重放。"
            )
        if grant_record is not None and not self.store.grant_consume(grant_record["grant_id"]):
            self.store.ledger_update(entry["id"], "denied", deny_reason="GRANT_EXHAUSTED")
            raise ActionDenied("GRANT_EXHAUSTED", "动作许可已用尽或过期。")
        self._emit(entry)

        self.store.ledger_update(entry["id"], "sent", sent_at=time.time())
        token = action_guard.ACTION.set(entry["id"])
        try:
            value = send()
        except Exception as error:
            # Only a provable non-send frees the key; anything else may have happened and
            # stays ``unknown`` until ``resolve_unknown`` (operator) or ``resolve`` (caller).
            state = (
                "failed_not_sent" if classify_failure(error) == "not_sent" else "unknown"
            )
            self.store.ledger_update(
                entry["id"], state, finished=time.time(), error=type(error).__name__
            )
            raise
        except BaseException as error:
            self.store.ledger_update(
                entry["id"], "unknown", finished=time.time(), error=type(error).__name__
            )
            raise
        finally:
            action_guard.ACTION.reset(token)
        if readback is not None:
            try:
                matched = bool(readback(value))
            except Exception as error:
                matched, entry["readback_error"] = False, type(error).__name__
            if not matched:
                self.store.ledger_update(
                    entry["id"], "unknown", finished=time.time(), readback={"matched": False}
                )
                raise ActionUnknown("写入后读回未匹配，结果未知，不会重放。")
        self.store.ledger_update(entry["id"], "confirmed", finished=time.time())
        return ActionResult("confirmed", entry["id"], value, flags=entry["flags"])

    def resolve_unknown(self, ledger_id, outcome, *, actor, note=""):
        """Close an unresolved row after the device state was read back.

        ``outcome`` is ``"applied"`` (row becomes ``confirmed``: the write took effect, it
        still is never resent) or ``"not_applied"`` (row becomes ``failed_not_sent``: a new
        attempt may be made).  Only ``intended``/``sent``/``unknown`` rows can be resolved.
        """
        if outcome not in ("applied", "not_applied"):
            raise ValueError("结果只能标记为 applied 或 not_applied。")
        row = self.store.ledger_get(ledger_id)
        if not row or row["state"] not in UNRESOLVED:
            raise ValueError("该动作记录不存在或没有待核对的结果。")
        return self.store.ledger_update(
            ledger_id,
            "confirmed" if outcome == "applied" else "failed_not_sent",
            resolved_by=actor,
            resolution=outcome,
            resolution_note=str(note)[:200],
            resolved_at=time.time(),
        )

    def _auto_resolve(self, row, resolve):
        """Ask the caller's read-back whether an earlier unknown write took effect."""
        try:
            applied = resolve(row)
        except Exception:
            return False
        if applied is None:
            return False
        self.resolve_unknown(
            row["id"], "applied" if applied else "not_applied", actor="auto-readback",
            note="按设备读回自动判定",
        )
        return True

    def _grant(self, grant, action_type, task_id, revision):
        """Resolve and check a grant (dict or id). Returns the record or None."""
        if not grant:
            return None
        grant_id = grant.get("grant_id") if isinstance(grant, dict) else grant
        record = self.store.grant_get(grant_id)
        if not record or record["action_type"] != action_type:
            return None
        if record.get("task_id") and record["task_id"] != task_id:
            return None
        if record.get("mode_revision") and record["mode_revision"] != revision:
            return None
        if record["expires"] <= time.time() or record["uses"] >= record["max_uses"]:
            return None
        return record

    def issue_grant(self, action_type, *, task_id=None, kind="task", ttl=600, max_uses=1, **extra):
        """Create a grant bound to the task's frozen (or current) mode revision."""
        action_type = normalize_action(action_type)
        _, revision, _ = self._mode(task_id)
        grant = {
            "grant_id": uuid.uuid4().hex,
            "kind": kind,
            "task_id": task_id,
            "action_type": action_type,
            "mode_revision": revision,
            "expires": time.time() + ttl,
            "max_uses": max_uses,
            **extra,
        }
        self.store.grant_put(grant)
        return grant["grant_id"]
