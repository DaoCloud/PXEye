"""Safe transport errors; raw arguments and responses are not public messages."""


class RedfishRequestError(RuntimeError):
    """``status`` is the HTTP status when the BMC answered; ``reason`` classifies a transport
    failure (``timeout``, ``refused``, ``unreachable``, ``tls``, ``reset``) and is ``None`` otherwise."""

    def __init__(self, message, status=None, reason=None):
        super().__init__(message)
        self.status = status
        self.reason = reason


class RPCRequestError(RuntimeError):
    """Only a local request-data parsing failure proves the RPC was not sent."""

    request_not_sent = True


class CoreConnectionError(RuntimeError):
    """Safe, actionable connection error; never contains raw command output."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class RPCMethodUnavailableError(RuntimeError):
    """The server does not expose a requested optional RPC contract."""

    request_not_sent = True


class ConfigurationError(RuntimeError):
    """A required local product configuration is absent or internally inconsistent."""

    request_not_sent = True


class RequestNotSent(RuntimeError):
    """The request provably never left or was refused before any effect (e.g. SSH auth failure)."""

    request_not_sent = True
