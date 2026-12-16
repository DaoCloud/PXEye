"""Task claiming, scheduling, recovery and operation lock policy."""

import copy
import json
import os
import threading
import time
import uuid
from pathlib import Path
from contextlib import nullcontext
from pxeye.common import local_iso
from pxeye.installation.executor import terminal_installer_failure
from pxeye.domain.workflow import installation_impact, authorize_impact, require_machine_creation
from pxeye.services.device_plans import bmc_choice
from pxeye.services.instances import check_release_pending
from pxeye.services import http_tasks
from pxeye.services import install_mode as site_install_mode
from pxeye.services.boot_transport import BootTransport, external_boot, site_boot_snapshot


def active_reason(task):
    """Why a device cannot take a new task; HTTP close-wait gets a specific explanation."""
    wait = (task.get("http") or {}).get("close_wait") or {}
    if wait.get("state") == "waiting":
        return (
            "%s 的任务 %s 正在结束：擦盘门闩已通过，安装器可能仍在写盘；需等安装器结束，"
            "最迟到 %s 之后才会释放设备并允许新建任务。"
            % (
                task["device"],
                task["id"],
                local_iso(wait.get("deadline")),
            )
        )
    return task["device"] + " 已有任务或待处理现场。"


class TaskCoordinator:
    def __init__(
        self,
        *,
        config,
        adapter,
        store,
        executor,
        resources,
        onboarding,
        device_config,
        os_library,
        discovery_status=None,
    ):
        self.config, self.adapter, self.store = config, adapter, store
        self.executor, self.resources = executor, resources
        self.onboarding, self.device_config = onboarding, device_config
        self.os_library = os_library
        # Held only for a check, a claim or a configuration change. Running
        # installations no longer hold it: each task is owned on its own below.
        self.worker_lock = threading.Lock()
        self.owned = {}  # task id -> Event, set when the thread working on it lets go
        self.installing = set()  # owned tasks that count against the site limit
        self.owned_lock = threading.Lock()
        self.dispatch_lock = threading.Lock()
        self.discovery_status = discovery_status

    def install_concurrency(self):
        value = self.config.get("default_install_concurrency", 5)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 50:
            return 5
        return value

    def installs_busy(self):
        """True while any task is being worked on or is waiting for a free slot."""
        with self.owned_lock:
            if self.owned:
                return True
        return bool(self.store.queued())

    def own(self, task_id, *, counted=False):
        """Make this thread the only one working on a task; False if someone already is."""
        with self.owned_lock:
            if task_id in self.owned:
                return False
            self.owned[task_id] = threading.Event()
            if counted:
                self.installing.add(task_id)
            return True

    def disown(self, task_id):
        with self.owned_lock:
            done = self.owned.pop(task_id, None)
            self.installing.discard(task_id)
        if done:
            done.set()

    def begin(self, task_id, *, counted=False):
        """Own a task for an operator action.

        Resource operations hold worker_lock for their whole duration, so taking
        it for this instant keeps them and task work from overlapping.
        """
        if not self.worker_lock.acquire(blocking=False):
            raise ValueError("已有核对或配置操作执行中，请稍后再试。")
        try:
            if not self.own(task_id, counted=counted):
                raise ValueError("该任务正在执行中，请稍后再试。")
        finally:
            self.worker_lock.release()

    def spawn(self, task_id, work, name):
        """Run work for an owned task in its own thread, then free it and refill slots."""

        def run():
            try:
                work()
            finally:
                self.disown(task_id)
                self.start_queue()

        threading.Thread(target=run, daemon=True, name=name).start()

    def recovery_observation_active(self, task):
        """Whether a restarted worker should keep observing this accepted install attempt."""
        return (
            task.get("stage") in ("boot", "pxe", "install", "handoff", "firstboot", "reboot")
            and task.get("observation_deadline", 0) > time.time()
            and (
                task.get("native_reinstall_requests") == 1
                or task.get("native_allocation_requests") == 1
            )
            and (Path(self.adapter.data) / "tasks" / task["id"] / "event-binding.json").exists()
        )

    def recover(self):
        auto_continue = []
        auto_repair = []
        closing = []
        for task in self.store.incomplete():
            if (task.get("close_request") or {}).get("state") == "closing":
                closing.append(task["id"])  # HTTP close wait: resume below, keep the device held
                continue
            recovery = task.get("automatic_recovery") or {}
            if recovery.get("state") in (
                "fallback_config_requesting",
                "fallback_reset_requesting",
                "standard_pxe_override_requesting",
                "standard_pxe_reset_requesting",
                "failed_bios_reset_requesting",
            ):
                recovery["state"] = "unknown"
                recovery["error"] = (
                    "服务在网络启动恢复写操作期间重启；结果需要核对，系统不会自动重放。"
                )
                running = next(
                    (item for item in recovery.get("steps", []) if item["status"] == "running"),
                    None,
                )
                if running:
                    self.executor.recovery_step(
                        recovery, running["id"], "failed", recovery["error"]
                    )
                task["observation_deadline"] = 0
                self.store.save(task)
            if task["status"] == "queued" and task.get("batch_id"):
                continue
            if task["status"] in ("running", "queued"):
                if (
                    self.recovery_observation_active(task)
                    or recovery.get("state") == "config_requesting"
                ):
                    auto_continue.append(task["id"])
                task["status"] = "needs_attention"
                try:
                    failure = terminal_installer_failure(self.executor.attempt_text(task))
                except OSError:
                    failure = None
                task["error"] = (
                    failure
                    or "服务更新或重启；保留设备锁和现场。具备本轮安装退出与可信身份时可仅继续验收。"
                )
                if failure:
                    task["installer_failure"] = {"kind": "installer_failed", "detail": failure}
                task["resume_available"] = self.executor.can_resume(task)
                task["prepare_available"] = self.executor.can_prepare(task)
                task["retry_available"] = self.executor.can_retry_install(task)
                task["restart_available"] = self.executor.can_restart_preinstall(task)
                task.setdefault("events", []).append(
                    {
                        "at": time.time(),
                        "stage": task.get("stage", "install"),
                        "message": task["error"],
                    }
                )
                self.store.save(task)
            elif task["status"] == "needs_attention":
                task["resume_available"] = self.executor.can_resume(task)
                task["prepare_available"] = self.executor.can_prepare(task)
                task["retry_available"] = self.executor.can_retry_install(task)
                task["restart_available"] = self.executor.can_restart_preinstall(task)
                self.store.save(task)
                if (
                    self.recovery_observation_active(task)
                    or recovery.get("state") == "config_requesting"
                ):
                    auto_continue.append(task["id"])
            if self.executor.can_start_automatic_recovery(task):
                auto_repair.append(task["id"])
        for task_id in closing:
            if self.own(task_id, counted=True):
                self.spawn(
                    task_id,
                    lambda task_id=task_id: self.executor.finish_close_requested(
                        self.store.get(task_id)
                    ),
                    "close-wait-" + task_id,
                )
        recovery_ids = list(dict.fromkeys(auto_repair + auto_continue))
        if recovery_ids:
            self.start_recovered(recovery_ids, set(auto_repair))
        elif self.store.queued():
            self.start_queue()

    def task_view(self, task):
        """Reconcile operator waivers and refresh available recovery actions."""
        task = self.reconcile_acceptance_skips(task)
        if task.get("status") != "needs_attention" or not task.get("execution_device"):
            return task
        result = dict(task)
        result["resume_available"] = self.executor.can_resume(result)
        result["retry_available"] = self.executor.can_retry_install(result)
        result["recovery_observing"] = not result[
            "resume_available"
        ] and self.recovery_observation_active(result)
        recovery = result.get("automatic_recovery") or {}
        if recovery.get("state") in (
            "config_requesting",
            "observing",
            "waiting_reboot",
            "waiting_installation",
            "fallback_config_requesting",
            "fallback_reset_requesting",
            "waiting_installation_retry",
            "standard_pxe_override_requesting",
            "standard_pxe_reset_requesting",
            "waiting_standard_pxe_retry",
            "failed_bios_reset_requesting",
        ):
            result["recovery_observing"] = True
        return result

    def reconcile_acceptance_skips(self, task):
        """Settle paused acceptance from persisted results; never issue device operations."""
        from pxeye.installation.acceptance_skips import acceptance_summary, apply_skips

        if (
            task.get("status") != "needs_attention"
            or task.get("stage") not in ("firstboot", "gpu_check", "reboot")
            or not task.get("acceptance_skips")
            or not self.own(task["id"])
        ):
            return task
        try:
            # Core may be slow or unavailable. Read it before taking SQLite's write
            # lock; query reconciliation must never submit a new boot policy.
            observed = self.store.get(task["id"]) or task
            observed_request = copy.deepcopy(
                observed.get("host_boot_intents", {}).get(
                    observed.get("active_host_boot_intent"), {}
                )
            )
            boot_status, boot_error = None, None
            if (
                external_boot(observed)
                and acceptance_summary(
                    observed,
                    services_required=self.adapter.config.get(
                        "service_connectivity_required", False
                    ),
                )["state"]
                == "completed"
            ):
                try:
                    boot_status = BootTransport(self.adapter, self.store).completion_status(
                        observed
                    )
                except (ValueError, RuntimeError, OSError) as error:
                    boot_error = str(error)
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT data FROM tasks WHERE id=?", (task["id"],)).fetchone()
                if row is None:
                    return task
                current = json.loads(row["data"])
                if (
                    current.get("status") != "needs_attention"
                    or current.get("stage") not in ("firstboot", "gpu_check", "reboot")
                    or not current.get("acceptance_skips")
                ):
                    return current
                summary = acceptance_summary(
                    current,
                    services_required=self.adapter.config.get(
                        "service_connectivity_required", False
                    ),
                )
                if summary["state"] == "completed" and external_boot(current):
                    current_request = current.get("host_boot_intents", {}).get(
                        current.get("active_host_boot_intent"), {}
                    )
                    if not external_boot(observed) or current_request != observed_request:
                        boot_error = "本轮引导意图已变化；请重新读取 Core 交接状态。"
                        boot_status = None
                    if boot_error or boot_status is None:
                        boot_error = boot_error or "尚未读回本轮 Core 本地盘交接状态。"
                        summary.update(state="pending", boot_handoff=boot_error)
                        current["error"] = boot_error
                    else:
                        BootTransport._record(current, boot_status)
                if current.get("acceptance_summary") == summary and not (
                    external_boot(current) and summary["state"] == "completed"
                ):
                    return current
                current["acceptance_summary"] = summary
                if summary["state"] == "completed":
                    now = time.time()
                    current.update(
                        status="completed",
                        stage="completed",
                        completed_at=now,
                        error=None,
                        last_acceptance_error=None,
                        resume_available=False,
                        retry_available=False,
                        prepare_available=False,
                        restart_available=False,
                        recovery_observing=False,
                        observation_deadline=0,
                        acceptance_completion="manual",
                    )
                    recovery = current.get("automatic_recovery")
                    if recovery:
                        recovery.update(state="completed", completed_at=now)
                    report = copy.deepcopy(
                        current.get("after_reboot")
                        or current.get("installation_checks")
                        or current.get("initial")
                        or {}
                    )
                    apply_skips({"report": report}, current)
                    current["receipt"] = {
                        "schema_version": 1,
                        "source": "nico-ui",
                        "task_id": current["id"],
                        "serial": current["device"],
                        "hostname": current.get("hostname"),
                        "acceptance_completion": "manual",
                        "completed_at": now,
                        "installation_checks": report,
                        "acceptance_summary": summary,
                        "acceptance_skips": copy.deepcopy(current["acceptance_skips"]),
                        "normal_reboot": report.get("checks", {}).get("normal_reboot") is True,
                        "unattended_standard_boot_certified": False,
                    }
                    if current.get("execution_device"):
                        # Without this the next task finds no device to reinstall.
                        self.executor.register_installed(current)
                    current.setdefault("events", []).append(
                        {
                            "at": now,
                            "stage": "completed",
                            "message": "安装验收已结束，包含手动跳过项目。",
                        }
                    )
                db.execute(
                    "UPDATE tasks SET status=?,data=? WHERE id=?",
                    (current["status"], json.dumps(current), current["id"]),
                )
                return current
        finally:
            self.disown(task["id"])

    def close_task(self, task_id, body, actor):
        """Request cooperative closure for any unfinished task."""

        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError("任务不存在。")
            task = json.loads(row["data"])
            if set(body) != {"confirm_serial"} or body["confirm_serial"] != task["device"]:
                raise ValueError("请确认要结束任务的设备序列号。")
            if task["status"] not in ("queued", "running", "needs_attention"):
                raise ValueError("任务已经结束。")
            if not task.get("close_request") or task["close_request"].get("state") == "failed":
                now = time.time()
                task["close_request"] = {"at": now, "actor": actor, "state": "requested"}
                task.setdefault("events", []).append(
                    {
                        "at": now,
                        "stage": task.get("stage", "queued"),
                        "message": "操作员请求结束任务；正在停止当前步骤并清理本轮引导。",
                    }
                )
                db.execute("UPDATE tasks SET data=? WHERE id=?", (json.dumps(task), task_id))

        # If nothing is working on this task, finish now. Otherwise its own
        # worker observes close_request at its next bounded poll and lets go;
        # other tasks are not waited for.
        def finish():
            try:
                current = self.store.get(task_id)
                if current:
                    self.executor.finish_close_requested(current)
            finally:
                self.disown(task_id)
            self.start_queue()

        if self.own(task_id):
            if self.executor.close_waits(self.store.get(task_id)):
                # HTTP, erase gate passed: the read-only wait must not hold this request.
                threading.Thread(target=finish, daemon=True, name=task_id + "-close-wait").start()
            else:
                finish()
        else:

            def finish_when_idle():
                while not self.own(task_id):
                    with self.owned_lock:
                        done = self.owned.get(task_id)
                    if done:
                        done.wait(30)
                finish()

            threading.Thread(
                target=finish_when_idle,
                daemon=True,
                name=task_id + "-close",
            ).start()
        return self.task_view(self.store.get(task_id))

    def start_recovered(self, task_ids, auto_repair=None):
        """Pick interrupted tasks back up, each in its own thread.

        They were already running before the restart, so they start at once and
        count against the site limit; waiting tasks follow as slots free up.
        """
        auto_repair = auto_repair or set()
        for task_id in task_ids:
            if self.own(task_id, counted=True):
                self.spawn(
                    task_id,
                    lambda task_id=task_id: self.recover_one(task_id, auto_repair),
                    "resume-observation-" + task_id,
                )
        self.start_queue()

    def recover_one(self, task_id, auto_repair):
        task = self.store.get(task_id)
        if not task or task["status"] != "needs_attention":
            return
        if task.get("close_request"):
            self.executor.finish_close_requested(task)
            return
        if task_id in auto_repair:
            try:
                self.executor.automatic_boot_recovery(task)
            except Exception as error:
                task = self.store.get(task_id) or task
                task["error"] = "自动恢复停止：" + str(error)
                self.store.save(task)
                return
            task = self.store.get(task_id) or task
        recovery = task.get("automatic_recovery") or {}
        if recovery.get("state") == "config_requesting":
            try:
                self.executor.reconcile_interrupted_boot_recovery(task)
            except RuntimeError as error:
                task["automatic_recovery_observation_error"] = str(error)
                self.store.save(task)
            task = self.store.get(task_id) or task
        if not self.recovery_observation_active(task):
            return
        remaining = max(0, task.get("observation_deadline", time.time() + 600) - time.time())
        deadline = time.monotonic() + remaining
        # Wait read-only until this same attempt has trustworthy identity.
        while time.monotonic() < deadline:
            # Installer events are written by the HTTP request thread.  Reload the
            # task so recovery progress and any concurrent state change are never
            # hidden by the object captured before the reboot.
            task = self.store.get(task_id) or task
            if task.get("close_request"):
                self.executor.finish_close_requested(task)
                break
            if task.get("status") not in ("needs_attention", "running"):
                break
            remaining = max(0, task.get("observation_deadline", time.time()) - time.time())
            deadline = max(deadline, time.monotonic() + remaining)
            if not task.get("automatic_recovery") and self.executor.can_start_automatic_recovery(
                task
            ):
                try:
                    self.executor.automatic_boot_recovery(task)
                except RuntimeError as error:
                    task["automatic_recovery_observation_error"] = str(error)
                    self.store.save(task)
                task = self.store.get(task_id) or task
            try:
                self.executor.observe_automatic_recovery(task)
            except RuntimeError as error:
                task["automatic_recovery_observation_error"] = str(error)
                self.store.save(task)
            recovery = task.get("automatic_recovery") or {}
            if (
                task.get("status") == "needs_attention"
                and recovery.get("state") == "completed"
                and task.get("installer_progress", {}).get("started")
            ):
                task["status"] = "running"
                task["error"] = None
                self.executor.event(
                    task,
                    "install",
                    "自动启动恢复完成，安装器正在运行。",
                )
            if self.executor.can_resume(task):
                recovery = task.get("automatic_recovery") or {}
                if recovery.get("state") in (
                    "waiting_installation",
                    "waiting_installation_retry",
                    "waiting_standard_pxe_retry",
                ):
                    recovery["state"] = "completed"
                    recovery["completed_at"] = time.time()
                    self.executor.recovery_step(
                        recovery,
                        "installation",
                        "completed",
                        "已取得本轮安装身份，进入系统验收。",
                    )
                task["status"] = "running"
                task["error"] = None
                self.store.save(task)
                self.executor.resume(task)
                break
            time.sleep(10)

    @staticmethod
    def installation_mode(observed):
        instances = observed["instances"]
        assigned = str((observed.get("machine") or {}).get("state", "")).startswith("Assigned")
        if len(instances) > 1 or (assigned and not instances):
            raise ValueError("NICo Machine 与 Instance 分配关系不明确，请刷新或检查实例状态。")
        return "reinstall" if instances else "first_install"

    @staticmethod
    def allocation_observation(observed):
        return {
            "machine_id": (observed.get("machine") or {}).get("id"),
            "instance_ids": [i["id"] for i in observed["instances"]],
            "first_install_ready": observed["first_install_ready"],
        }

    def batch_preflight(self, body, owner):
        if not {"mode", "profile_id", "devices"} <= set(body) or set(body) - {
            "mode", "profile_id", "devices", "allow_reinstall"
        } or body["mode"] not in (
            "auto",
            "first_install",
            "reinstall",
        ):
            raise ValueError("请提供安装设备及逐机配置。")
        allow_reinstall = body.get("allow_reinstall", False)
        if not isinstance(allow_reinstall, bool):
            raise ValueError("allow_reinstall 需为布尔值。")
        devices = body["devices"]
        if not isinstance(devices, list) or not 1 <= len(devices) <= 50:
            raise ValueError("每批选择 1–50 台设备。")
        if any(
            not isinstance(d, dict)
            or not {"serial", "hostname"} <= set(d)
            or set(d) - {"serial", "hostname", "disk_serial", "bmc_choice"}
            for d in devices
        ):
            raise ValueError("逐机配置字段无效。")
        if len({d["serial"] for d in devices}) != len(devices) or len(
            {d["hostname"] for d in devices}
        ) != len(devices):
            raise ValueError("同一批次的设备和 hostname 不能重复。")

        def check_all():
            checks = []
            discovery = None
            site_mode = site_install_mode.snapshot(self.adapter)
            site_install_mode.check_policy(site_mode)
            http = site_mode["mode"] == "http"
            if not http and any("disk_serial" not in d for d in devices):
                raise ValueError("逐机配置字段无效。")  # NICo mode: unchanged, disk_serial is required
            if allow_reinstall and not http:
                # NICo mode keeps its own Instance-based reinstall semantics.
                raise ValueError("仅 HTTP 引导装机模式支持“允许覆盖已有系统”。")
            # HTTP mode creates tasks from the PXEye-local inventory: no NICo observation.
            observations = (
                None
                if http
                else self.onboarding.observed(
                    [self.onboarding.inventory_row(d["serial"]) for d in devices]
                )
            )
            for row in devices:
                if http:
                    active = self.store.active(row["serial"])
                    if active:
                        raise ValueError(active_reason(active))
                    profile_id = (
                        None if body["mode"] == "auto" else body["profile_id"]
                    ) or None
                    check = http_tasks.preflight(
                        self.adapter,
                        self.resources,
                        row["serial"],
                        row["hostname"],
                        body_mode=body["mode"],
                        profile_id=profile_id,
                        disk_serial=row.get("disk_serial"),
                        allow_reinstall=allow_reinstall,
                    )
                    check["allocation_observation"] = {
                        "machine_id": None,
                        "instance_ids": [],
                        "first_install_ready": False,
                    }
                    check["impact"] = installation_impact(check, self.config)
                    checks.append(check)
                    continue
                check_release_pending(self.adapter, row["serial"])
                if self.store.active(row["serial"]):
                    raise ValueError(row["serial"] + " 已有任务或待处理现场。")
                with bmc_choice(row["serial"], row.get("bmc_choice", "require_planned")):
                    observed = observations[row["serial"]]
                    mode = self.installation_mode(observed)
                    if body["mode"] != "auto" and body["mode"] != mode:
                        raise ValueError("设备分配状态已变化，请刷新后重新检查。")
                    if mode == "first_install":
                        profile_id = (
                            self.device_config.get(row["serial"]).get("profile_id")
                            if body["mode"] == "auto"
                            else body["profile_id"]
                        )
                        if not profile_id:
                            raise ValueError(row["serial"] + " 请先在设备规划中选择安装方案。")
                        check = (
                            self.onboarding.preflight(
                                row["serial"], row["hostname"], profile_id, row["disk_serial"]
                            )
                            if observed["first_install_ready"]
                            else self.onboarding.deferred_preflight(
                                row["serial"], row["hostname"], profile_id, row["disk_serial"]
                            )
                        )
                        if check.get("deferred_first_install"):
                            try:
                                declared = self.onboarding.inventory_row(row["serial"])
                                self.onboarding.check_preparation(declared)
                                self.onboarding.check_scout_boot_guard(
                                    declared, observed["machine"]
                                )
                                probe, _ = self.onboarding.probe(
                                    declared, managed=bool(observed["machine"])
                                )
                                if not observed["machine"] and self.discovery_status:
                                    if discovery is None:
                                        discovery = self.discovery_status()
                                    credential_state = discovery.get("credential_state", "ready")
                                    if (
                                        discovery["state"] == "paused"
                                        or credential_state != "ready"
                                    ):
                                        gate = self.adapter.rpc(
                                            "DetermineMachineIngestionState",
                                            {
                                                "ip_address": probe["bmc_ip"],
                                                "mac_address": declared["bmc_mac_address"],
                                            },
                                        )
                                        if (
                                            gate.get("machineIngestionState", "NotDiscovered")
                                            == "NotDiscovered"
                                        ):
                                            if credential_state != "ready":
                                                raise ValueError(
                                                    "本站点接管凭据尚未就绪或无法核验，请先在站点设置检查。"
                                                )
                                            raise ValueError(
                                                "站点发现已暂停，此 BMC 尚未被发现。请在“站点设置 → 站点发现”启用后重试。"
                                            )
                                    require_machine_creation(discovery)
                                check["checks"].append(
                                    {
                                        "name": "BMC身份、启动网络配置及Scout保护",
                                        "passed": True,
                                        "detail": "只读核对通过；不代表物理引导链路已验证",
                                    }
                                )
                            except (ValueError, RuntimeError) as error:
                                check["checks"].append(
                                    {"name": "设备接入条件", "passed": False, "detail": str(error)}
                                )
                                check["passed"] = False
                    else:
                        check = self.adapter.preflight(
                            row["serial"],
                            row["hostname"],
                            native_observation=observed,
                        )
                        if check["scope"]["instance_id"] != observed["instances"][0]["id"]:
                            raise ValueError(
                                "执行配置与 NICo 当前 Instance 不一致，请刷新设备后重新检查。"
                            )
                check["mode"] = mode
                check["allocation_observation"] = self.allocation_observation(observed)
                check["impact"] = installation_impact(check, self.config)
                checks.append(check)
            addresses = [
                c.get("installation_plan", {}).get("management_ip")
                for c in checks
                if c.get("installation_plan")
            ]
            if len(set(addresses)) != len(addresses):
                raise ValueError("本批次存在重复管理 IP，请先修改设备清单。")
            modes = {c["mode"] for c in checks}
            result = {
                "id": uuid.uuid4().hex,
                "owner": owner,
                "mode": next(iter(modes)) if len(modes) == 1 else "mixed",
                "profile_id": body["profile_id"],
                "checks": checks,
                "passed": all(c["passed"] for c in checks),
                "checked_at": time.time(),
                "max_concurrency": self.install_concurrency(),
                "install_mode": site_mode["mode"],
                "install_mode_revision": site_mode["revision"],
            }
            self.store.preflight(result["id"], result, lifetime=900)
            public = copy.deepcopy(result)
            public.pop("owner", None)
            for check in public["checks"]:
                check.pop("execution_device", None)
            return public

        return self.configure(check_all, during_installs=True)

    def submit_batch(self, body, owner, actor):
        if set(body) - {
            "preflight_id",
            "request_key",
            "confirm_serials",
            "confirm_disk",
            "confirm_reboot",
            "cleanup_scope",
            "confirm_reinstall",
        } or not {
            "preflight_id",
            "request_key",
            "confirm_serials",
            "confirm_disk",
            "confirm_reboot",
        } <= set(body):
            raise ValueError("批量提交字段不完整。")
        if not isinstance(body["request_key"], str) or not 16 <= len(body["request_key"]) <= 80:
            raise ValueError("无效的幂等请求标识。")
        existing = self.store.batch(body["request_key"])
        if existing:
            if existing["preflight_id"] != body["preflight_id"] or existing["owner"] != owner:
                raise ValueError("幂等请求标识已用于另一批次。")
            return existing

        def claim():
            with self.store.db() as db:
                row = db.execute(
                    "SELECT data,expires,used FROM preflights WHERE id=?", (body["preflight_id"],)
                ).fetchone()
            if not row or row["used"] or row["expires"] < time.time():
                raise ValueError("批量预检已失效，请重新检查。")
            check = json.loads(row["data"])
            serials = [c["device"] for c in check["checks"]]
            if (
                body["confirm_serials"] != serials
                or body["confirm_disk"] is not True
                or body["confirm_reboot"] is not True
            ):
                raise ValueError("请核对全部设备 SN、逐机系统盘及重启验收范围。")
            reinstall_serials = [c["device"] for c in check["checks"] if c.get("allow_reinstall")]
            confirmed_reinstall = body.get("confirm_reinstall") or []
            if confirmed_reinstall != reinstall_serials:
                raise ValueError(
                    "本批次允许覆盖已有系统（重装），请逐台确认这些设备的序列号（confirm_reinstall）。"
                    if reinstall_serials
                    else "本批次未允许重装，不应提交 confirm_reinstall。"
                )
            frozen = site_install_mode.snapshot(self.adapter)
            if check.get("install_mode_revision") not in (None, frozen["revision"]):
                raise ValueError("站点装机模式已变化，请重新检查。")
            http = frozen["mode"] == "http"
            tasks = []
            batch_id = "BATCH-" + time.strftime("%Y%m%d-") + uuid.uuid4().hex[:10]
            for c in check["checks"]:
                if http and self.store.active(c["device"]):
                    raise ValueError(active_reason(self.store.active(c["device"])))
                check_release_pending(self.adapter, c["device"])
                if not c["passed"]:
                    raise ValueError("批次存在预检阻断项。")
                impact = authorize_impact(c, self.config, body.get("cleanup_scope"))
                if impact != c.get("impact"):
                    raise ValueError("站点策略已变化，请重新核对安装影响。")
                plan = copy.deepcopy(c["installation_plan"])
                device = copy.deepcopy(c.get("execution_device"))
                if http:
                    if not device:
                        raise ValueError("HTTP 预检缺少本地执行设备，请重新检查。")
                    device["instance_id"] = str(uuid.uuid4())  # per-task id; no NICo Instance
                elif c["mode"] == "first_install" and device:
                    device["instance_id"] = str(uuid.uuid4())
                elif c["mode"] != "first_install" and not device:
                    # Compatibility for a preflight created by an older running version.
                    device = self.adapter.target_device(c["device"], plan)
                task = {
                    "id": "UI-" + time.strftime("%Y%m%d-") + uuid.uuid4().hex[:10],
                    "batch_id": batch_id,
                    "mode": c["mode"],
                    "device": c["device"],
                    "hostname": c["hostname"],
                    "status": "queued",
                    "stage": "queued",
                    "created_at": time.time(),
                    "actor": actor,
                    "events": [],
                    "profile": (device or {}).get("profile", c.get("profile_id")),
                    "disk_wwn": (device or {}).get("disk_wwn"),
                    "disk_serial": (device or {}).get("disk_serial", c.get("disk_serial")),
                    "instance_id": (device or {}).get("instance_id"),
                    "management_ip": (device or {}).get(
                        "management_ip", c.get("scope", {}).get("management_ip")
                    ),
                    "current_management_ip": plan.get("current_management_ip"),
                    "installation_plan": plan,
                    "boot_network": site_boot_snapshot(self.adapter),
                    **site_install_mode.task_fields(self.adapter),
                    "impact_authorization": impact | {"confirmed_at": time.time(), "actor": actor},
                    "execution_device": device,
                    "gpu_environment_check": bool(
                        (device or {}).get("gpu_environment_check", False)
                    ),
                    "deferred_bootstrap": bool(c.get("deferred_first_install")),
                    **({"allow_reinstall": bool(c.get("allow_reinstall"))} if http else {}),
                    "source": "nico-ui",
                    "executor": {
                        "namespace": os.environ.get("POD_NAMESPACE")
                        or self.config.get("site", {}).get("namespace"),
                        "controller": self.config.get("site", {}).get("deployment"),
                        "pod_uid": os.environ.get("POD_UID"),
                        "node": os.environ.get("NODE_NAME"),
                    },
                }
                if http and c.get("allow_reinstall"):
                    now = time.time()
                    judged = (c.get("reinstall") or {}).get("label", "未判定")
                    task["reinstall_confirmation"] = {
                        "serial": c["device"],
                        "disk_serial": task["disk_serial"],
                        "actor": actor,
                        "confirmed_at": now,
                        "preflight_state": (c.get("reinstall") or {}).get("state"),
                    }
                    task["events"].append(
                        {
                            "at": now,
                            "stage": "queued",
                            "message": "操作员已逐台确认序列号 %s，允许覆盖已有系统（重装）；批次预检重装判定：%s；将擦除系统盘 %s 上的现有数据。"
                            % (c["device"], judged, task["disk_serial"]),
                        }
                    )
                tasks.append(task)
            batch = {
                "id": batch_id,
                "mode": check["mode"],
                "profile_id": check["profile_id"],
                "owner": owner,
                "preflight_id": body["preflight_id"],
                "created_at": time.time(),
                "actor": actor,
                # Freeze the site default when the batch is created. Later site changes only
                # affect new batches and cannot change the execution contract already accepted.
                "max_concurrency": self.install_concurrency(),
                "task_ids": [t["id"] for t in tasks],
            }
            key, _ = self.store.claim_batch(
                body["preflight_id"], batch, tasks, body["request_key"], owner
            )
            return self.store.batch(key)

        result = self.configure(claim, during_installs=True)
        self.start_queue()
        return result

    def start_queue(self):
        """Start waiting tasks, oldest first, while the site limit has free slots.

        The limit is read each time, so a changed site setting applies to
        whatever is still waiting. A batch is only how tasks were submitted.
        """
        with self.dispatch_lock:
            limit = self.install_concurrency()
            for task in self.store.queued():
                with self.owned_lock:
                    if len(self.installing) >= limit:
                        break
                if not self.own(task["id"], counted=True):
                    continue  # already picked up, or an operator action holds it
                self.spawn(task["id"], lambda task=task: self.run_queued(task), task["id"])

    def run_queued(self, task):
        try:
            self.executor.run(task)
        except Exception as error:
            # The executor reports its own failures. If one escapes before it
            # could, park the task so the queue cannot pick it up forever.
            current = self.store.get(task["id"]) or task
            if current.get("status") == "queued":
                current.update(status="needs_attention", error="任务未能启动：" + str(error))
                self.store.save(current)

    def os_lock(self):
        library = getattr(self, "os_library", None)
        return library.lock if library else nullcontext()

    def plan(self, action):
        with self.os_lock():
            return action()

    def configure(self, action, *, during_installs=False):
        """Run one check, claim or configuration change at a time.

        Site configuration still waits until nothing is installing or queued.
        Steps that belong to installing itself pass during_installs=True.
        """
        if not self.worker_lock.acquire(blocking=False):
            raise ValueError("已有核对或配置操作执行中，请稍后再试。")
        try:
            if not during_installs and self.installs_busy():
                raise ValueError("已有安装或资源操作执行中，请稍后再试。")
            with self.os_lock():
                return action()
        finally:
            self.worker_lock.release()

    def switch_install_mode(self, target, expected_revision, confirmation, actor, reason=None):
        """Switch under worker_lock, the lock every task creation holds while claiming."""
        if not self.worker_lock.acquire(blocking=False):
            raise ValueError("已有核对或配置操作执行中，请稍后再试。")
        try:
            if self.installs_busy():
                raise ValueError("已有安装任务在执行或排队，暂不能切换装机模式。")
            return site_install_mode.switch(
                self.adapter, self.store, target, expected_revision, confirmation, actor, reason
            )
        finally:
            self.worker_lock.release()

    def apply_network(self, sid):
        if not self.worker_lock.acquire(blocking=False):
            raise ValueError("已有安装或资源应用任务执行中。")
        if self.installs_busy():
            self.worker_lock.release()
            raise ValueError("已有安装或资源应用任务执行中。")
        try:
            result = self.resources.apply_network(sid)
            if result["status"] == "waiting_deletion":

                def work():
                    try:
                        self.resources.finish_network_replacement(sid)
                    except Exception as error:
                        print("NETWORK_APPLY_ERROR", type(error).__name__, flush=True)
                    finally:
                        self.worker_lock.release()

                threading.Thread(target=work, daemon=True, name="network-" + sid).start()
                return result
        except Exception:
            self.worker_lock.release()
            raise
        self.worker_lock.release()
        return result

    def submit(self, body, actor):
        allowed = {
            "device",
            "hostname",
            "preflight_id",
            "request_key",
            "confirm_serial",
            "confirm_disk",
            "confirm_reboot",
        }
        if set(body) != allowed:
            raise ValueError("提交字段不完整或含未知字段。")
        site_mode = site_install_mode.snapshot(self.adapter)
        site_install_mode.check_policy(site_mode)
        http = site_mode["mode"] == "http"
        check = None
        if http:
            # HTTP mode: the stored preflight carries the local execution device and plan.
            with self.store.db() as db:
                stored = db.execute(
                    "SELECT data,expires,used FROM preflights WHERE id=?", (body["preflight_id"],)
                ).fetchone()
            if not stored or stored["used"] or stored["expires"] < time.time():
                raise ValueError("预检已失效或已提交，请重新检查。")
            check = json.loads(stored["data"])
            if check.get("install_mode_revision") not in (None, site_mode["revision"]):
                raise ValueError("站点装机模式已变化，请重新检查。")
            if not check.get("passed") or not check.get("execution_device"):
                raise ValueError("存在预检阻断项。")
            if self.store.active(check["device"]):
                raise ValueError(active_reason(self.store.active(check["device"])))
            if check.get("allow_reinstall"):
                raise ValueError("覆盖已有系统需通过批量安装并逐台确认序列号。")
            device = check["execution_device"]
        else:
            self.ensure_executable(body["device"])
            device = self.adapter.device(body["device"])
        if (
            body["confirm_serial"] != device["serial"]
            or body["confirm_disk"] is not True
            or body["confirm_reboot"] is not True
        ):
            raise ValueError("请核对设备 SN、系统盘及验收重启范围。")
        if not isinstance(body["request_key"], str) or not 16 <= len(body["request_key"]) <= 80:
            raise ValueError("无效的幂等请求标识。")
        if not self.worker_lock.acquire(blocking=False):
            # A retransmission of the same request should return the existing task.
            with self.store.db() as db:
                row = db.execute(
                    "SELECT data FROM tasks WHERE request_key=?", (body["request_key"],)
                ).fetchone()
            if row:
                return json.loads(row["data"])
            raise ValueError("已有核对或配置操作执行中，请稍后再试。")
        try:
            if site_install_mode.snapshot(self.adapter)["revision"] != site_mode["revision"]:
                raise ValueError("站点装机模式已变化，请重新检查。")
            with self.os_lock():
                if http:
                    plan = copy.deepcopy(check["installation_plan"])
                    device = copy.deepcopy(check["execution_device"])
                    device["instance_id"] = str(uuid.uuid4())  # per-task id; no NICo Instance
                else:
                    plan = self.resources.execution_plan(body["device"])
                    device = self.adapter.target_device(body["device"], plan)
                task = {
                    "id": "UI-" + time.strftime("%Y%m%d-") + uuid.uuid4().hex[:10],
                    "device": device["serial"],
                    "hostname": body["hostname"],
                    "status": "queued",
                    "stage": "queued",
                    "actor": actor,
                    "created_at": time.time(),
                    "events": [],
                    "instance_id": device["instance_id"],
                    "profile": device["profile"],
                    "disk_wwn": device["disk_wwn"],
                    "disk_serial": device.get("disk_serial"),
                    "management_ip": device["management_ip"],
                    "current_management_ip": plan["current_management_ip"],
                    "installation_plan": plan,
                    "boot_network": site_boot_snapshot(self.adapter),
                    **site_install_mode.task_fields(self.adapter),
                    "execution_device": device,
                    "gpu_environment_check": bool(
                        (device or {}).get("gpu_environment_check", False)
                    ),
                    "executor": {
                        "namespace": os.environ.get("POD_NAMESPACE")
                        or self.config.get("site", {}).get("namespace"),
                        "controller": self.config.get("site", {}).get("deployment"),
                        "pod_uid": os.environ.get("POD_UID"),
                        "node": os.environ.get("NODE_NAME"),
                    },
                    "source": "nico-ui",
                }
                if http:
                    task.update(
                        mode=check["mode"],
                        allow_reinstall=bool(check.get("allow_reinstall")),
                        impact_authorization=authorize_impact(check, self.config, None)
                        | {"confirmed_at": time.time(), "actor": actor},
                    )
                task, created = self.store.claim(body["preflight_id"], task, body["request_key"])
        finally:
            self.worker_lock.release()
        if created:
            self.start_queue()
        return task

    def ensure_executable(self, serial):
        device = next((d for d in self.resources.devices() if d["serial"] == serial), None)
        if not device or not device["executable"]:
            raise ValueError((device or {}).get("execution_reason", "设备尚未接入重装执行范围。"))

    def preparation_preflight(self, task_id, owner):
        def check():
            task = self.store.get(task_id)
            if (
                not task
                or task["status"] != "needs_attention"
                or not self.executor.can_prepare(task)
            ):
                raise ValueError("该任务不能继续设备准备；请查看已执行动作。")
            from pxeye.services.device_config import DeviceConfig

            intent = DeviceConfig(self.adapter, self.resources).get(task["device"])
            profile = intent.get("profile_id") or task["profile"]
            hostname = intent.get("hostname") or task["hostname"]
            disk = intent.get("disk_serial") or task.get("disk_serial")
            with bmc_choice(
                task["device"], task["installation_plan"].get("bmc_choice", "require_planned")
            ):
                result = self.onboarding.deferred_preflight(
                    task["device"], hostname, profile, disk, task_id=task_id
                )
            result["impact"] = installation_impact(result, self.config)
            result["previous_scope"] = task.get("impact_authorization")
            result["previous_plan"] = {
                k: task["installation_plan"].get(k)
                for k in ("device_plan_revision", "management_ip", "disk_serial", "profile_id")
            }
            result.update(
                id=uuid.uuid4().hex, type="continue_prepare", task_id=task_id, owner=owner
            )
            self.store.preflight(result["id"], result, lifetime=900)
            return {k: v for k, v in result.items() if k != "owner"}

        return self.configure(check, during_installs=True)

    def continue_preparation(self, task_id, body, owner, actor):
        if (
            set(body) - {"preflight_id", "confirm_serial", "confirm_reboot", "cleanup_scope"}
            or not {"preflight_id", "confirm_serial", "confirm_reboot"} <= set(body)
            or body["confirm_reboot"] is not True
        ):
            raise ValueError("请核对继续设备准备及安装范围。")

        def claim():
            task = self.store.get(task_id)
            if (
                not task
                or task["status"] != "needs_attention"
                or not self.executor.can_prepare(task)
                or body["confirm_serial"] != task["device"]
            ):
                raise ValueError("任务当前不允许继续设备准备。")
            with self.store.db() as db:
                row = db.execute(
                    "SELECT * FROM preflights WHERE id=?", (body["preflight_id"],)
                ).fetchone()
            if not row or row["used"] or row["expires"] < time.time():
                raise ValueError("规划核对已失效，请重新检查。")
            check = json.loads(row["data"])
            if (
                check.get("type") != "continue_prepare"
                or check["task_id"] != task_id
                or check["owner"] != owner
            ):
                raise ValueError("继续准备的规划核对与任务不匹配。")
            with bmc_choice(
                task["device"], check["installation_plan"].get("bmc_choice", "require_planned")
            ):
                fresh = self.onboarding.deferred_preflight(
                    task["device"],
                    check["hostname"],
                    check["profile_id"],
                    check["disk_serial"],
                    task_id=task_id,
                )
            impact = authorize_impact(fresh, self.config, body.get("cleanup_scope"))
            if impact != check.get("impact"):
                raise ValueError("站点策略已变化，请重新核对。")
            if (
                fresh["installation_plan"] != check["installation_plan"]
                or fresh["snapshot"] != check["snapshot"]
            ):
                raise ValueError("规划已变化，请重新检查。")
            task.setdefault("preparation_continuations", []).append(
                {
                    "at": time.time(),
                    "actor": actor,
                    "previous_plan": task["installation_plan"],
                    "previous_preflight": task["preflight"],
                }
            )
            task.update(
                status="queued",
                error=None,
                prepare_available=False,
                stage="queued",
                impact_authorization=impact | {"confirmed_at": time.time(), "actor": actor},
                hostname=check["hostname"],
                profile=check["profile_id"],
                disk_serial=check["disk_serial"],
                management_ip=check["scope"]["management_ip"],
                installation_plan=check["installation_plan"],
                preflight=check,
            )
            # Consume once and update the same reserved task in one transaction.
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute(
                    "UPDATE preflights SET used=1 WHERE id=? AND used=0", (body["preflight_id"],)
                ).rowcount
                if changed != 1:
                    raise ValueError("该规划核对已被使用。")
                db.execute(
                    "UPDATE tasks SET status=?,data=? WHERE id=?",
                    ("queued", json.dumps(task), task_id),
                )
            return task

        task = self.configure(claim, during_installs=True)
        self.start_queue()
        return task

    def restart_preflight(self, task_id, owner):
        def check():
            task = self.store.get(task_id)
            if not task:
                raise ValueError("任务不存在。")
            result = self.executor.restart_preflight(task)
            result.update(id=uuid.uuid4().hex, type="restart_preinstall", owner=owner)
            self.store.preflight(result["id"], result)
            return {k: v for k, v in result.items() if k != "owner"}

        return self.configure(check, during_installs=True)

    def restart_install(self, task_id, body, owner, actor):
        if (
            set(body) != {"preflight_id", "confirm_serial", "confirm_reboot"}
            or body["confirm_reboot"] is not True
        ):
            raise ValueError("请核对原任务的系统盘、地址及重装范围。")

        def claim():
            task = self.store.get(task_id)
            if not task or body["confirm_serial"] != task["device"]:
                raise ValueError("任务与设备不匹配。")
            fresh = self.executor.restart_preflight(task)
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT * FROM preflights WHERE id=?", (body["preflight_id"],)
                ).fetchone()
                if not row or row["used"] or row["expires"] < time.time():
                    raise ValueError("检查已过期或已使用，请重新检查。")
                check = json.loads(row["data"])
                if (
                    check.get("type") != "restart_preinstall"
                    or check.get("task_id") != task_id
                    or check.get("owner") != owner
                    or not fresh["passed"]
                    or not check.get("passed")
                    or check.get("binding") != fresh["binding"]
                ):
                    raise ValueError("检查与当前任务、会话或现场不匹配，请重新检查。")
                task.setdefault("preinstall_continuations", []).append(
                    {"at": time.time(), "actor": actor, "error": task.get("error")}
                )
                task.update(status="queued", stage="queued", error=None, restart_available=False)
                task.setdefault("events", []).append(
                    {
                        "at": time.time(),
                        "stage": "queued",
                        "message": "UI 已重新核对原任务、当前系统及目标规划；确认继续原任务安装。",
                    }
                )
                db.execute("UPDATE preflights SET used=1 WHERE id=?", (body["preflight_id"],))
                db.execute(
                    "UPDATE tasks SET status=?,data=? WHERE id=?",
                    ("queued", json.dumps(task), task_id),
                )
            return task

        result = self.configure(claim, during_installs=True)
        self.start_queue()
        return result

    def retry_install_preflight(self, task_id, owner):
        def check():
            task = self.store.get(task_id)
            if not task or task["status"] != "needs_attention":
                raise ValueError("任务当前不允许重试安装。")
            result = self.executor.install_retry_preflight(task)
            result.update(id=uuid.uuid4().hex, type="retry_install", owner=owner)
            self.store.preflight(result["id"], result)
            return {k: v for k, v in result.items() if k != "owner"}

        return self.configure(check, during_installs=True)

    def retry_install(self, task_id, body, owner, actor):
        if (
            set(body)
            not in (
                {"preflight_id", "confirm_serial", "confirm_reboot"},
                {"preflight_id", "confirm_serial", "confirm_reboot", "confirm_disk_serial"},
            )
            or body["confirm_reboot"] is not True
        ):
            raise ValueError("请确认原任务系统盘与安装重试范围。")

        def claim():
            task = self.store.get(task_id)
            if (
                not task
                or task["status"] != "needs_attention"
                or body["confirm_serial"] != task["device"]
            ):
                raise ValueError("任务当前不允许重试安装。")
            fresh = self.executor.install_retry_preflight(task)
            if (
                fresh.get("requires_disk_confirmation")
                and body.get("confirm_disk_serial") != fresh["disk_serial"]
            ):
                raise ValueError("本轮已进入写盘阶段；请填写原系统盘序列号，明确确认重新覆盖该盘。")
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT * FROM preflights WHERE id=?", (body["preflight_id"],)
                ).fetchone()
                if not row or row["used"] or row["expires"] < time.time():
                    raise ValueError("重试核对已过期或已使用，请重新检查。")
                check = json.loads(row["data"])
                if (
                    check.get("type") != "retry_install"
                    or check.get("task_id") != task_id
                    or check.get("owner") != owner
                    or check.get("binding") != fresh["binding"]
                ):
                    raise ValueError("重试核对与当前任务、会话或现场不匹配。")
                verified = self.executor.verified_retry_configuration(task)
                source_offset = (
                    task["retry_attempt"]["source_offset"]
                    if verified
                    else task.get("console_attempt_offset", 0)
                )
                task.setdefault("installation_retries", []).append(
                    {
                        "at": time.time(),
                        "actor": actor,
                        "reason": fresh.get("failure_kind")
                        or (task.get("installer_failure") or {}).get(
                            "kind", "storage_config_before_write"
                        ),
                        "previous_config_version": task["config_version"],
                        "previous_attempt": task.get("retry_attempt"),
                        "confirmed_disk_serial": body.get("confirm_disk_serial"),
                        "apt_repair": task.get("apt_repair"),
                    }
                )
                task.update(
                    status="queued",
                    stage="queued",
                    error=None,
                    retry_available=False,
                    retry_existing_install=True,
                    installer_failure=None,
                    retry_config_requested=verified,
                    retry_boot_requested=False,
                    retry_attempt={
                        "number": task.get("native_retry_requests", 0) + 1,
                        "state": "config_verified" if verified else "claimed",
                        "source_offset": source_offset,
                    },
                )
                db.execute("UPDATE preflights SET used=1 WHERE id=?", (body["preflight_id"],))
                db.execute(
                    "UPDATE tasks SET status=?,data=? WHERE id=?",
                    (task["status"], json.dumps(task), task_id),
                )
            return task

        result = self.configure(claim, during_installs=True)
        self.start_queue()
        return result

    def skip_acceptance(self, task_id, body, actor):
        from pxeye.installation.acceptance_skips import CHECKS

        if (
            set(body) != {"check"}
            or not isinstance(body["check"], str)
            or body["check"] not in CHECKS
        ):
            raise ValueError("请选择有效的验收项目。")
        name = body["check"]
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError("任务不存在。")
            task = json.loads(row["data"])
            if task["status"] not in ("running", "needs_attention") or task.get("stage") not in (
                "firstboot",
                "gpu_check",
                "reboot",
            ):
                raise ValueError("仅安装验收阶段的未结束任务可以手动跳过。")
            report = (
                task.get("installation_checks")
                or task.get("after_reboot")
                or task.get("initial")
                or {}
            )
            skips = task.setdefault("acceptance_skips", {})
            skips.setdefault(
                name,
                {
                    "actor": actor,
                    "at": time.time(),
                    "label": CHECKS[name],
                    "observed_check": report.get("checks", {}).get(name),
                    "observed_errors": report.get("check_errors", {}).get(name, []),
                },
            )
            db.execute("UPDATE tasks SET data=? WHERE id=?", (json.dumps(task), task_id))
        return self.task_view(task)

    def resume(self, task_id, body, actor):
        task = self.store.get(task_id)
        if task is None or task["status"] != "needs_attention":
            raise ValueError("任务当前不允许继续验收。")
        if (
            set(body) != {"confirm_serial", "confirm_reboot"}
            or body["confirm_serial"] != task["device"]
            or body["confirm_reboot"] is not True
        ):
            raise ValueError("请确认设备 SN 和继续首启/普通重启范围。")
        # Other devices may be installing; only this task must be free.
        self.begin(task_id)
        try:
            task = self.store.get(task_id)
            if task is None or task["status"] != "needs_attention":
                raise ValueError("任务当前不允许继续验收。")
            if not self.executor.can_resume(task):
                raise ValueError(
                    "缺少本轮可信 SSH 身份、安装已报告失败，或已请求普通重启，须先核对现场。"
                )
            recovery = task.get("automatic_recovery") or {}
            if recovery.get("state") in (
                "observing",
                "waiting_reboot",
                "waiting_installation",
                "waiting_installation_retry",
                "waiting_standard_pxe_retry",
            ):
                recovery["state"] = "completed"
                recovery["completed_at"] = time.time()
                self.executor.recovery_step(
                    recovery, "installation", "completed", "已取得本轮安装身份，进入系统验收。"
                )
            task["status"] = "running"
            task["error"] = None
            task["resume_available"] = False
            task.setdefault("continuations", []).append(
                {
                    "at": time.time(),
                    "actor": actor,
                    "namespace": os.environ.get("POD_NAMESPACE")
                    or self.config.get("site", {}).get("namespace"),
                    "controller": self.config.get("site", {}).get("deployment"),
                    "pod_uid": os.environ.get("POD_UID"),
                    "node": os.environ.get("NODE_NAME"),
                }
            )
            self.store.save(task)
        except Exception:
            self.disown(task_id)
            raise
        self.spawn(task_id, lambda: self.executor.resume(task), task["id"] + "-acceptance")
        return task
