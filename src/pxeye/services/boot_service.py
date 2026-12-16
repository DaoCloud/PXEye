"""HTTP boot decisions: claims, root grub.cfg dispatch, material and seed authorization.

This module holds no sockets; ``pxeye.api.boot_http`` is the transport.  All state lives in
the store (``boot_claims`` / ``boot_tokens``) and in the frozen task, never in files.

Claim record (``boot_claims.data``), fields owned by this module unless noted:

* ``id`` (opaque, random), ``task_id``, ``serial``, ``state``  -- required by the store.
* ``os_id`` and ``arch`` (``aarch64`` | ``x86_64``)           -- set by ``issue_claim`` (task side).
* ``expires``       epoch seconds; an expired claim is treated as revoked.
* ``client_ip``, ``bound_at``                                   -- set by the first shim GET.
* ``kernel_done`` / ``initrd_done``                             -- complete transfers.
* ``console``       optional kernel console device (``ttyS0``), validated.
* ``iso_param``     kernel parameter name that carried the ISO URL in the dispatched grub.cfg
  (``url`` | ``iso-url``) and ``iso_param_reason`` (why); written at dispatch.
* ``events``        bounded list of non-secret events ``{ts, kind, ip, detail}``.

Claim states: ``issued`` (armed, unbound) -> ``bound`` (armed, IP bound) -> ``disarmed``
(kernel and initrd both fully served; seed, ISO and the erase token stay valid) or
``revoked``.  Only ``issued``/``bound`` claims of a task that is still active and frozen in
``http`` mode are ARMED; "armed" is therefore database state, never file existence.

Seed tokens are minted here, when the armed grub.cfg is dispatched; only the SHA-256 of a
token is stored (``boot_tokens`` rows with ``data.purpose == "seed"``).  They are *not*
single-use because cloud-init fetches several files and may retry.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
import uuid
from urllib.parse import unquote

from pxeye.persistence.store import ACTIVE
from pxeye.services import http_boot_config, install_mode
from pxeye.services.os_library import HTTP_MATERIAL_FILES, capabilities_current, iso_param_choice

LOG = logging.getLogger("pxeye.boot")

CLAIM_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
TOKEN_ID = re.compile(r"[A-Za-z0-9_-]{20,128}")
TASK_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
ARMED_STATES = ("issued", "bound")
SEED_FILES = ("user-data", "meta-data", "vendor-data")
# Public file name under /m/<os_id>/ -> (row material name, file inside the OS folder)
MATERIAL_FILES = {
    "shim": ("shim", HTTP_MATERIAL_FILES["shim"]),
    "grub": ("grub", HTTP_MATERIAL_FILES["grub"]),
    "kernel": ("kernel", "kernel"),
    "initrd": ("initrd", "initrd"),
    "install.iso": ("iso", "install.iso"),
}
BOOT_FILES = {
    "bootaa64.efi": ("shim", "aarch64"),
    "bootx64.efi": ("shim", "x86_64"),
    "grubaa64.efi": ("grub", "aarch64"),
    "grubx64.efi": ("grub", "x86_64"),
}
EVENT_LIMIT = 200


class BootDenied(Exception):
    """A boot request that must be answered with ``status`` and a short, secret-free reason."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


def normalize_path(raw):
    """Return a clean absolute path, or ``None`` for anything suspicious.

    Collapses ``//`` (shim/grub build such URLs), drops the query, percent-decodes once and
    refuses traversal, backslashes, control characters and NUL.
    """
    path = unquote(raw.split("?", 1)[0].split("#", 1)[0])
    if not path.startswith("/") or "\\" in path or any(ord(c) < 32 for c in path):
        return None
    path = re.sub(r"/+", "/", path)
    if any(part in ("..", ".") for part in path.split("/")):
        return None
    return path


def redact_path(path):
    """Path for logs: claim ids shortened, seed tokens removed."""
    path = re.sub(r"^/t/([^/]{0,6})[^/]*", r"/t/\1…", path)
    return re.sub(r"^/seed/([^/]*)/[^/]*", r"/seed/\1/<redacted>", path)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class BootService:
    def __init__(self, app, settings=None):
        self.app = app
        self.settings = settings if settings is not None else {}
        self.lock = threading.RLock()  # claim read-modify-write; one process owns the store

    # ---- plumbing ------------------------------------------------------------------------
    @property
    def store(self):
        return self.app.store

    @property
    def adapter(self):
        return self.app.adapter

    def now(self):
        return time.time()

    def seed_ttl(self):
        return http_boot_config.seed_ttl(self.adapter, self.settings)

    def base_url(self, host_header):
        configured = http_boot_config.public_base_url(self.adapter, self.settings)[0]
        if configured:
            return configured
        if host_header and re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,260}", host_header):
            return "http://" + host_header
        raise BootDenied(409, "boot base URL unknown")

    # ---- claims (task side) --------------------------------------------------------------
    def issue_claim(self, task, os_id, arch, ttl=6 * 3600, console=None):
        """Create an armed, unbound claim for ``task``. Returns the claim dict.

        Called by the HTTP install executor; the caller must have the task frozen in ``http``
        mode.  Revokes any earlier armed claim of the same task.
        """
        if install_mode.task_mode(task) != "http":
            raise ValueError("task is not in http install mode")
        if arch not in ("aarch64", "x86_64"):
            raise ValueError("unsupported architecture")
        if arch not in http_boot_config.enabled_arches(self.adapter):
            raise ValueError("architecture disabled in HTTP boot settings")
        if console is not None and not re.fullmatch(r"(?:ttyS|ttyAMA|hvc|ttyTHS)\d+", console):
            raise ValueError("invalid console")
        with self.lock:
            for old in self.store.boot_claims(task_id=task["id"], states=ARMED_STATES):
                self._set_state(old, "revoked", "superseded")
            claim = {
                "id": secrets.token_urlsafe(24),
                "task_id": task["id"],
                "serial": (task.get("execution_device") or {}).get("serial")
                or task.get("serial")
                or task.get("device"),
                "state": "issued",
                "os_id": str(uuid.UUID(os_id)),
                "arch": arch,
                "expires": self.now() + ttl,
                "events": [],
            }
            if console:
                claim["console"] = console
            self.store.boot_claim_put(claim)
            return claim

    def rearm_claim(self, claim_id, ttl, reason):
        """Make a bound/disarmed claim of a still-active task bootable again (same id).

        Used for the one iso-param fallback restart: the firmware must be able to fetch shim and
        the dispatcher to serve grub.cfg/kernel/initrd again.  Transfer flags and the client
        binding are cleared; the event history is kept and a ``claim_rearmed`` event marks the
        new epoch.  A revoked claim or an inactive task is never revived.
        """
        with self.lock:
            claim = self.store.boot_claim_get(claim_id)
            if not claim or claim["state"] == "revoked" or not self.task_active(claim):
                raise ValueError("claim cannot be re-armed")
            for key in ("client_ip", "bound_at", "kernel_done", "initrd_done"):
                claim.pop(key, None)
            claim["state"] = "issued"
            claim["expires"] = max(claim.get("expires", 0), self.now() + ttl)
            self._event(claim, "claim_rearmed", None, reason)
            return claim

    def revoke_claim(self, claim_id, reason="revoked"):
        with self.lock:
            claim = self.store.boot_claim_get(claim_id)
            if claim and claim["state"] != "revoked":
                self._set_state(claim, "revoked", reason)
            return claim

    def claim_path(self, claim, filename="bootaa64.efi"):
        """Relative boot-file path for DHCP/proxy configuration."""
        return "/t/" + claim["id"] + "/" + filename

    # ---- state helpers -------------------------------------------------------------------
    def _set_state(self, claim, state, detail=None):
        claim["state"] = state
        self._event(claim, "state_" + state, None, detail)

    def _event(self, claim, kind, ip, detail=None):
        """Append a non-secret event and persist (caller holds the lock when mutating)."""
        events = claim.setdefault("events", [])
        events.append({"ts": round(self.now(), 3), "kind": kind, "ip": ip, "detail": detail})
        del events[:-EVENT_LIMIT]
        self.store.boot_claim_put(claim)
        LOG.info("boot event kind=%s claim=%s ip=%s", kind, claim["id"][:6], ip)

    def record(self, claim_id, kind, ip, detail=None, mutate=None):
        with self.lock:
            claim = self.store.boot_claim_get(claim_id)
            if not claim:
                return None
            if mutate:
                mutate(claim)
            self._event(claim, kind, ip, detail)
            return claim

    def task_active(self, claim):
        """The frozen task must still be running in http mode (DB state)."""
        task = self.store.get(claim["task_id"])
        return bool(
            task
            and task.get("status") in ACTIVE
            and install_mode.task_mode(task) == "http"
        )

    def claim_armed(self, claim):
        return (
            claim["state"] in ARMED_STATES
            and claim.get("expires", 0) > self.now()
            and self.task_active(claim)
        )

    def _bound_by_ip(self, ip, exclude=None):
        return [
            c
            for c in self.store.boot_claims(states=("bound",))
            if c.get("client_ip") == ip and c["id"] != exclude and self.claim_armed(c)
        ]

    def claim_for_ip(self, ip, states=("bound", "disarmed")):
        """Most recently bound live claim of ``ip`` (None if none, or ambiguous)."""
        rows = [
            c
            for c in self.store.boot_claims(states=states)
            if c.get("client_ip") == ip and c.get("expires", 0) > self.now()
        ]
        rows.sort(key=lambda c: c.get("bound_at", 0), reverse=True)
        return rows[0] if rows else None

    # ---- tiny helpers for fetch authorization --------------------------------------------
    def _material(self, os_id, public_name):
        """(path, size, etag) of an OS material after the existing material checks."""
        try:
            key = str(uuid.UUID(os_id))
            row = self.app.os_library.read(key)
        except (ValueError, AttributeError, OSError):
            raise BootDenied(404, "unknown material") from None
        if row.get("status") not in ("prepared", "registered"):
            raise BootDenied(404, "material not ready")
        if public_name not in MATERIAL_FILES:
            raise BootDenied(404, "unknown material")
        name, filename = MATERIAL_FILES[public_name]
        entry = next((m for m in row.get("materials", []) if m.get("name") == name), None)
        if not entry:
            raise BootDenied(404, "material not extracted")
        if entry.get("scope") == "http" and entry.get("file") != filename:
            raise BootDenied(409, "material record mismatch")
        return row, self.app.os_library.root / key / filename, entry

    # ---- request handlers (return the data the transport sends) --------------------------
    def authorize_boot_file(self, claim_id, filename, ip):
        """/t/<claim>/<bootaa64.efi|grubaa64.efi|...>; binds the claim on a shim GET."""
        spec = BOOT_FILES.get(filename)
        if not spec or not CLAIM_ID.fullmatch(claim_id):
            raise BootDenied(404, "unknown boot file")
        role, arch = spec
        with self.lock:
            claim = self.store.boot_claim_get(claim_id)
            if not claim:
                raise BootDenied(404, "unknown claim")
            if claim["state"] in ("revoked", "disarmed") or claim.get("expires", 0) <= self.now():
                raise BootDenied(410, "claim no longer valid")
            if not self.task_active(claim):
                raise BootDenied(410, "task no longer active")
            if claim.get("arch") != arch:
                raise BootDenied(409, "architecture mismatch")
            if role == "shim":
                if claim["state"] == "issued":
                    others = self._bound_by_ip(ip, exclude=claim_id)
                    if others:
                        # Source-address ambiguity (SNAT, shared NIC): never guess.
                        self._event(claim, "claim_bind_rejected", ip, "ip bound to another claim")
                        raise BootDenied(403, "client address already bound")
                    claim.update(client_ip=ip, bound_at=self.now())
                    claim["state"] = "bound"
                elif claim.get("client_ip") != ip:
                    self._event(claim, "claim_bind_rejected", ip, "claim bound to another address")
                    raise BootDenied(403, "claim bound to another client")
                self._event(claim, "shim_get", ip, filename)
            else:
                if claim["state"] != "bound" or claim.get("client_ip") != ip:
                    self._event(claim, "claim_bind_rejected", ip, "grub fetch without binding")
                    raise BootDenied(403, "claim not bound to this client")
                self._event(claim, "grub_get", ip, filename)
        os_id = claim.get("os_id")
        if not os_id:
            raise BootDenied(409, "claim has no OS")
        row, path, entry = self._material(os_id, role)
        if row.get("architecture") != arch:
            raise BootDenied(409, "architecture mismatch")
        return path, entry["size"]

    def authorize_material(self, os_id, public_name, ip):
        """/m/<os>/<kernel|initrd|install.iso|shim|grub>: only for the bound claim's own OS."""
        row, path, entry = self._material(os_id, public_name)
        claim = self.claim_for_ip(ip)
        if public_name in ("shim", "grub"):
            # UEFI loaders are normally served through /t/<claim>/; direct fetches need a binding.
            states = ("bound",)
        elif public_name == "install.iso":
            states = ("bound", "disarmed")
        else:
            states = ("bound",)
        if not claim or claim["state"] not in states or claim.get("os_id") != row["id"]:
            if claim:
                self.record(claim["id"], "claim_bind_rejected", ip, "material not permitted")
            raise BootDenied(403, "no matching boot claim")
        if claim["state"] == "bound" and not self.claim_armed(claim):
            raise BootDenied(410, "claim no longer valid")
        if claim["state"] == "disarmed" and not self.task_active(claim):
            raise BootDenied(410, "task no longer active")
        kind = {"kernel": "kernel_get", "initrd": "initrd_get", "install.iso": "iso_get"}.get(
            public_name, "grub_get" if public_name == "grub" else "shim_get"
        )
        self.record(claim["id"], kind, ip, public_name)
        return path, entry["size"], claim["id"]

    def transfer_complete(self, claim_id, public_name, ip):
        """Called by the transport after the *whole* file was sent. May disarm the claim."""
        if public_name not in ("kernel", "initrd"):
            return

        def mutate(claim):
            claim[public_name + "_done"] = True
            if (
                claim.get("kernel_done")
                and claim.get("initrd_done")
                and claim["state"] in ARMED_STATES
            ):
                claim["state"] = "disarmed"

        claim = self.record(claim_id, public_name + "_complete", ip, mutate=mutate)
        if claim and claim["state"] == "disarmed":
            LOG.info("boot claim %s disarmed", claim_id[:6])

    # ---- grub.cfg ---------------------------------------------------------------------------
    HOLD_CFG = (
        "# PXEye safe hold: no installation is armed for this client.\n"
        "set timeout=0\n"
        "set default=0\n"
        'menuentry "PXEye hold" {\n'
        '  echo "No installation is armed for this host. Retrying in 30 seconds."\n'
        "  sleep 30\n"
        "  configfile /grub.cfg\n"
        "}\n"
    )

    def grub_cfg(self, ip, host_header):
        """Dispatch the root grub.cfg by client IP. Returns ``(text, kind)``."""
        with self.lock:
            candidates = [
                c
                for c in self.store.boot_claims(states=("bound",))
                if c.get("client_ip") == ip
            ]
            armed = [c for c in candidates if self.claim_armed(c)]
            if len(armed) > 1:
                LOG.warning("grub.cfg hold: %d armed claims share one client address", len(armed))
                return self.HOLD_CFG, "hold_ambiguous"
            if not armed:
                kind = "hold_stale" if candidates else "hold_unbound"
                if candidates:
                    self.record(candidates[0]["id"], "grubcfg_dispatched", ip, kind)
                else:
                    LOG.info("grub.cfg dispatched kind=%s", kind)
                return self.HOLD_CFG, kind
            claim = armed[0]
            try:
                base = self.base_url(host_header)
                os_id = str(uuid.UUID(claim["os_id"]))
                os_row = self._material(os_id, "kernel")[0]
                self._material(os_id, "initrd")
                self._material(os_id, "install.iso")
            except (BootDenied, KeyError, ValueError):
                self.record(claim["id"], "grubcfg_dispatched", ip, "hold_materials")
                return self.HOLD_CFG, "hold_materials"
            token = secrets.token_urlsafe(32)
            now = self.now()
            self.store.boot_token_put(
                token_hash(token),
                claim["id"],
                claim["task_id"],
                now + self.seed_ttl(),
                {"purpose": "seed", "ip": ip},
            )
            iso_url = base + "/m/" + os_id + "/install.iso"
            os_view = self.app.os_library.boot_view(os_row)
            iso_param, iso_reason = iso_param_choice(os_view, iso_url)
            claim.update(iso_param=iso_param, iso_param_reason=iso_reason)
            self._event(claim, "grubcfg_dispatched", ip, "armed")
            self._event(claim, "iso_param", ip, iso_param + ":" + iso_reason)
        if not capabilities_current(self.app.os_library.boot_view(os_row)):
            try:
                self.app.os_library.ensure_capabilities(os_id)  # background; this render stays url=
            except Exception:
                LOG.warning("boot capability probe could not be scheduled")
        console = claim.get("console")
        # Ownership of each parameter: ip= kernel/initramfs; <iso_param>= casper (``url=`` is also
        # read by cloud-init, which then fetches the ISO again); cloud-config-url= cloud-init (always
        # /dev/null, so cloud-init stops consuming ``url=``; same as the NICo-mode parameters);
        # ds= cloud-init; autoinstall subiquity; console= kernel.
        args = [
            "ip=dhcp",
            "autoinstall",
            iso_param + "=" + iso_url,
            "cloud-config-url=/dev/null",
            "ds=nocloud-net\\;s=" + base + "/seed/" + claim["task_id"] + "/" + token + "/",
            "console=tty0",
        ]
        if console:
            args.append("console=" + console + ",115200n8")
        text = (
            "set timeout=0\n"
            "set default=0\n"
            'menuentry "PXEye autoinstall" {\n'
            "  linux /m/" + os_id + "/kernel " + " ".join(args) + "\n"
            "  initrd /m/" + os_id + "/initrd\n"
            "}\n"
        )
        return text, "armed"

    # ---- seed --------------------------------------------------------------------------------
    def _token_row(self, token):
        # Read-only peek: the store only exposes one-time consumption, seeds are re-readable.
        with self.store.db() as db:
            return db.execute(
                "SELECT claim_id,task_id,expires,data FROM boot_tokens WHERE token_hash=?",
                (token_hash(token),),
            ).fetchone()

    def seed(self, task_id, token, name, ip):
        """Authorize and return ``bytes`` for /seed/<task>/<token>/<name>."""
        if (
            name not in SEED_FILES
            or not TASK_ID.fullmatch(task_id)
            or not TOKEN_ID.fullmatch(token)
        ):
            raise BootDenied(404, "unknown seed")
        row = self._token_row(token)
        if not row or not hmac.compare_digest(row["task_id"], task_id):
            raise BootDenied(403, "invalid token")
        try:
            purpose = json.loads(row["data"]).get("purpose")
        except ValueError:
            purpose = None
        if purpose != "seed" or row["expires"] <= self.now():
            raise BootDenied(403 if purpose != "seed" else 410, "token not valid")
        claim = self.store.boot_claim_get(row["claim_id"])
        if not claim or claim["task_id"] != task_id or claim["state"] == "revoked":
            raise BootDenied(410, "claim no longer valid")
        task = self.store.get(task_id)
        if not task or task.get("status") not in ACTIVE or install_mode.task_mode(task) != "http":
            raise BootDenied(410, "task no longer active")
        # The installer may DHCP a different address than the UEFI loader: the token, not the
        # source address, authorizes the seed.
        data = self._seed_bytes(task, name)
        self.record(claim["id"], "seed_get", ip, name)
        return data

    def _seed_bytes(self, task, name):
        """Seed material prepared by the install executor.

        Layout (written by the executor): ``<data>/tasks/<id>/http-seed/<name>``; the task
        records ``task["http_install"]["user_data_sha256"]`` and user-data must match it.
        meta-data and vendor-data default to a minimal body when not prepared.
        """
        folder = self.adapter.data / "tasks" / task["id"] / "http-seed"
        path = folder / name
        expected = (task.get("http_install") or {}).get("user_data_sha256")
        try:
            data = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        except OSError:
            data = None
        if name == "user-data":
            if not expected or data is None:
                raise BootDenied(409, "seed not prepared")
            if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected):
                raise BootDenied(409, "seed does not match the task")
            return data
        if data is not None:
            return data
        return ("instance-id: " + task["id"] + "\n").encode() if name == "meta-data" else b""
