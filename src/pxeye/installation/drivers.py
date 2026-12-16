"""Install drivers selected by the task's *frozen* ``install_mode`` (never the live site mode).

``NicoDriver`` is a thin delegate to the existing ``Executor`` methods (no code moved, no
behaviour change).  ``HttpDriver`` delegates to ``HttpInstaller``.  ``Executor.run`` asks
``driver_for`` and lets the driver run the whole task; the task's top-level status/stage/event
log stay owned by the executor.
"""

from pxeye.services import install_mode


class InstallDriver:
    """Interface; ``name`` equals the frozen mode."""

    name = ""

    def __init__(self, executor):
        self.executor = executor

    def run(self, task):
        raise NotImplementedError

    def capabilities(self, task):
        """Operator-visible recovery actions: can_retry/can_resume/can_prepare/can_restart/auto_recovery."""
        raise NotImplementedError

    def cancel(self, task):
        raise NotImplementedError

    def close_waits(self, task):
        """True when ending the task must first wait (read-only) for a running installer."""
        return False

    def receipt_evidence(self, task, device):
        raise NotImplementedError


class NicoDriver(InstallDriver):
    name = "nico"

    def run(self, task):
        return self.executor.run_nico(task)

    def capabilities(self, task):
        ex = self.executor
        return {
            "can_retry": ex.can_retry_install(task),
            "can_resume": ex.can_resume(task),
            "can_prepare": ex.can_prepare(task),
            "can_restart": ex.can_restart_preinstall(task),
            "auto_recovery": ex.can_start_automatic_recovery(task),
        }

    def cancel(self, task):
        return self.executor.boot_transport.cancel(task)

    def receipt_evidence(self, task, device):
        return {"mode": "nico"}


class HttpDriver(InstallDriver):
    name = "http"

    def installer(self, task):
        from pxeye.installation.http_install import HttpInstaller

        return HttpInstaller(self.executor, task)

    def run(self, task):
        return self.installer(task).run()

    def capabilities(self, task):
        # Once the erase gate passed nothing is retried automatically; before it, a new task
        # (new attempt/claim/tokens) is required.  The NICo recovery paths do not apply.
        return {
            "can_retry": False,
            "can_resume": False,
            "can_prepare": False,
            "can_restart": False,
            "auto_recovery": False,
        }

    def cancel(self, task):
        return self.installer(task).cancel(task)

    def close_waits(self, task):
        return self.installer(task).close_waits()

    def receipt_evidence(self, task, device):
        from pxeye.installation import http_receipt

        return http_receipt.evidence(task, device)


def driver_for(task, adapter, executor=None):
    """``adapter`` is accepted for symmetry with the other seams; the mode is the task's own."""
    if install_mode.task_mode(task) == "http":
        return HttpDriver(executor)
    return NicoDriver(executor)
