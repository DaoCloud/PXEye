"""Transport-side write classification and helpers to route writes through the gateway.

Nothing here talks to a device.  Call sites keep their existing callable (``send``) and wrap
it; the gateway records the intent before ``send`` runs and never replays an unknown result.

Wrappers (``gateway`` is ``adapter.gateway``; ``call`` is a zero-argument callable that
performs the one real write; the return value is whatever ``call`` returned):

    send_core(gateway, task_id, action, argv_or_rpc, call, *, params=None, **opts)
        ``argv_or_rpc`` is the Core CLI argv list or the RPC method name.  Reads
        (``show*`` CLI, ``Find*/Get*/Determine*/List*`` RPC) bypass the gateway.
    send_http(gateway, task_id, action, method, path, call, *, params=None, **opts)
        Redfish/HTTP; ``GET/HEAD/OPTIONS`` bypass the gateway.
    send_ssh(gateway, task_id, action, label, call, *, write=True, params=None, **opts)
        SSH script; only ``write=True`` goes through the gateway.

``**opts`` are forwarded to ``ActionGateway.execute``: ``actor``, ``grant``, ``max_attempts``,
``readback``.  ``params`` should carry ``serial``, ``purpose`` and ``attempt`` (they form the
idempotency key) plus a transport label; secrets are redacted by the gateway.

Transport-level backstop: low-level clients may call ``require(kind, detail, gateway=...)``
before sending; with no gateway-issued context the write is recorded as ``ungated_write``
(audit) or raises ``UngatedWrite`` (enforce).
"""

from contextvars import ContextVar

ACTION = ContextVar("pxeye_action", default=None)

READ_RPC_PREFIXES = ("Find", "Get", "Determine", "List", "Search", "Count", "Check", "Show")
READ_HTTP_METHODS = ("GET", "HEAD", "OPTIONS")


class UngatedWrite(RuntimeError):
    """A write reached a transport without a gateway-issued action (enforce mode)."""

    code = "UNGATED_WRITE"


def is_write_rpc(method):
    return not str(method).startswith(READ_RPC_PREFIXES)


def is_write_core_cli(argv):
    """Core CLI is a write unless the verb is ``show*`` (``... show`` or ``show-*``)."""
    words = [str(w) for w in argv if not str(w).startswith("-")]
    return not any(w == "show" or w.startswith("show") for w in words)


def is_write_http(method):
    return str(method).upper() not in READ_HTTP_METHODS


def audit_label(kind, detail):
    """Short, secret-free label for ledger/transport (never include bodies or credentials)."""
    if isinstance(detail, (list, tuple)):
        detail = " ".join(str(x) for x in detail[:6])
    return "%s:%s" % (kind, str(detail)[:120])


def current():
    return ACTION.get()


def require(kind, detail, *, gateway=None):
    """Backstop for transports. Returns True when the write is covered by a gateway action."""
    if ACTION.get() is not None:
        return True
    if gateway is None:
        return False
    gateway.record_ungated(kind, audit_label(kind, detail))
    return False


def _run(gateway, task_id, action, label, call, params, opts):
    params = dict(params or {})
    params.setdefault("transport", label)
    return gateway.execute(task_id, action, params, call, **opts).value


def send_core(gateway, task_id, action, argv_or_rpc, call, *, params=None, **opts):
    is_cli = isinstance(argv_or_rpc, (list, tuple))
    write = is_write_core_cli(argv_or_rpc) if is_cli else is_write_rpc(argv_or_rpc)
    if not write:
        return call()
    return _run(gateway, task_id, action, audit_label("core_cli" if is_cli else "core_rpc", argv_or_rpc), call, params, opts)


def send_http(gateway, task_id, action, method, path, call, *, params=None, **opts):
    if not is_write_http(method):
        return call()
    return _run(gateway, task_id, action, audit_label("redfish", "%s %s" % (method, path)), call, params, opts)


def send_ssh(gateway, task_id, action, label, call, *, write=True, params=None, **opts):
    if not write:
        return call()
    return _run(gateway, task_id, action, audit_label("ssh", label), call, params, opts)
