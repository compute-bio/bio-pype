"""Local parallel queue using ProcessPoolExecutor.

Worker processes execute commands and return exit codes via futures.
The parent (queue runner) is the sole writer of YAML status — no shared
state between worker processes and the in-memory resource tracker.

Bug classes fixed vs. the old Pool+worker-writes-YAML approach:
 - Resource leak: LocalResourceManager.release() now happens in the parent
   immediately when a future completes, not after a YAML read latency.
 - Race: cancel + resubmit no longer leaves stale resource allocations.
 - Status regression: "completed"/"failed" cannot be overwritten by a
   late "submitted"/"running" write from a different process.
"""

import os
import shlex
import signal
import subprocess
from concurrent.futures import CancelledError, ProcessPoolExecutor
from typing import Any, Dict, Optional, Tuple

from psutil import cpu_count, virtual_memory

from pype.__config__ import (
    PYPE_GPU,
    PYPE_MEM,
    PYPE_NCPU,
    PYPE_NPU,
    PYPE_QUEUE_POLL_INTERVAL,
)
from pype.exceptions import PypeError
from pype.misc import bases_format, generate_uid
from pype.utils.logs import PipelineLogDir, QueueLogDir
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import QueueCommandHandler
from pype.utils.queues import register  # noqa: F401 — queue module entry point
from pype.utils.queues import (
    ResourceManager,
    cascade_cancel_dependents,
    yaml_dump,
)
from pype.utils.runtime import JobStatus

if PYPE_NCPU:
    MAX_CPU = int(PYPE_NCPU)
else:
    MAX_CPU = cpu_count()

if PYPE_MEM:
    MAX_MEM = bases_format(PYPE_MEM, 1024)
else:
    MAX_MEM = virtual_memory()[1]

MAX_GPU = int(PYPE_GPU) if PYPE_GPU else None
MAX_NPU = int(PYPE_NPU) if PYPE_NPU else None


# ===== Resource manager =====


class LocalResourceManager(ResourceManager):
    """Track CPU/memory/GPU/NPU allocations for local parallel execution."""

    def __init__(self, max_cpus, max_mem, max_gpus=None, max_npus=None):
        self.max_cpus = max_cpus
        self.max_mem = max_mem
        self.max_gpus = max_gpus
        self.max_npus = max_npus
        self.allocated: Dict[str, Tuple[int, int, int, int]] = {}

    def can_allocate(
        self, cpus: int, mem: int, gpus: int = 0, npus: int = 0
    ) -> bool:
        used_cpu = sum(c for c, m, g, n in self.allocated.values())
        used_mem = sum(m for c, m, g, n in self.allocated.values())
        if used_cpu + cpus > self.max_cpus or used_mem + mem > self.max_mem:
            return False
        if self.max_gpus is not None:
            if (
                sum(g for c, m, g, n in self.allocated.values()) + gpus
                > self.max_gpus
            ):
                return False
        if self.max_npus is not None:
            if (
                sum(n for c, m, g, n in self.allocated.values()) + npus
                > self.max_npus
            ):
                return False
        return True

    def allocate(
        self, task_id: str, cpus: int, mem: int, gpus: int = 0, npus: int = 0
    ) -> None:
        self.allocated[task_id] = (cpus, mem, gpus, npus)

    def release(self, task_id: str) -> None:
        self.allocated.pop(task_id, None)

    def get_stats(self) -> Dict[str, Any]:
        used_cpu = sum(c for c, m, g, n in self.allocated.values())
        used_mem = sum(m for c, m, g, n in self.allocated.values())
        stats = {
            "used_cpus": used_cpu,
            "max_cpus": self.max_cpus,
            "pct_cpu": (
                100.0 * used_cpu / self.max_cpus if self.max_cpus > 0 else 0
            ),
            "used_mem": used_mem,
            "max_mem": self.max_mem,
            "pct_mem": (
                100.0 * used_mem / self.max_mem if self.max_mem > 0 else 0
            ),
            "running_tasks": len(self.allocated),
        }
        if self.max_gpus is not None:
            used_gpu = sum(g for c, m, g, n in self.allocated.values())
            stats["used_gpus"] = used_gpu
            stats["max_gpus"] = self.max_gpus
            stats["pct_gpu"] = (
                100.0 * used_gpu / self.max_gpus if self.max_gpus > 0 else 0
            )
        if self.max_npus is not None:
            used_npu = sum(n for c, m, g, n in self.allocated.values())
            stats["used_npus"] = used_npu
            stats["max_npus"] = self.max_npus
            stats["pct_npu"] = (
                100.0 * used_npu / self.max_npus if self.max_npus > 0 else 0
            )
        return stats


# ===== Handler (used by resume/API cancel path) =====


class ParallelCommandHandler(QueueCommandHandler):
    """Queue operations for the API/resume cancel path.

    Not used during normal parallel execution — ParallelQueue manages
    submission and monitoring directly via ProcessPoolExecutor futures.
    Used only when an external caller (resume, API command) needs to
    cancel a running job by killing its PID from the YAML.
    """

    def __init__(self, runtime_file: Optional[str] = None, log: Any = None):
        self.runtime_file = runtime_file
        self.log = log

    def submit_job(self, command, requirements, run_id=None, queue_deps=None):
        raise NotImplementedError("ParallelCommandHandler is for cancel only")

    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        raise NotImplementedError("ParallelCommandHandler is for cancel only")

    def _cancel_job_impl(self, queue_id: str) -> bool:
        """Kill a running job by PID stored in YAML.

        YAML is keyed by run_id; queue_id is the submission_id stored as a field.
        Scan for the entry whose queue_id field matches, then SIGTERM its pid.
        """
        if not self.runtime_file:
            return True
        try:
            import yaml as _yaml

            with open(self.runtime_file, "r") as f:
                runtime_data = _yaml.safe_load(f) or {}
            pid = None
            for job_data in runtime_data.values():
                if (
                    isinstance(job_data, dict)
                    and job_data.get("queue_id") == queue_id
                ):
                    pid = job_data.get("pid")
                    break
            if pid:
                try:
                    os.kill(pid, signal.SIGTERM)
                    if self.log:
                        self.log.log.info(
                            f"Sent SIGTERM to pid {pid} for job {queue_id}"
                        )
                except ProcessLookupError:
                    pass
                except PermissionError:
                    if self.log:
                        self.log.log.error(
                            f"Permission denied killing pid {pid}"
                        )
                    return False
        except Exception as e:
            if self.log:
                self.log.log.error(f"Error cancelling job {queue_id}: {e}")
            return False
        return True

    def get_queue_load(self) -> int:
        return 0


# ===== Worker function (module-level for pickling) =====


def _run_command(run_id: str, command: str, log_dir: str) -> int:
    """Execute command in a worker process, return exit code.

    Writes nothing to YAML — the parent reads the exit code from the future
    and handles all YAML updates. PID is written to log_dir/.pid so the
    parent can read it without any cross-process queue (avoids pickling).

    Leading KEY=value tokens are stripped from the command and injected into
    the subprocess environment via env= so shell-style var assignments (e.g.
    PYPE_SNIPPET_REQUIREMENTS=...) work the same as in shell-wrapped queues.
    """
    parts = shlex.split(command)
    env = dict(os.environ)
    while parts and "=" in parts[0] and not parts[0].startswith(("-", "/")):
        key, val = parts.pop(0).split("=", 1)
        env[key] = val

    os.makedirs(log_dir, exist_ok=True)
    qlog = QueueLogDir(log_dir)
    pid_file = qlog.pid_file
    stdout = qlog.stdout
    stderr = qlog.stderr
    with open(stdout, "wt") as out, open(stderr, "wt") as err:
        proc = subprocess.Popen(parts, stdout=out, stderr=err, env=env)
        try:
            with open(pid_file, "wt") as f:
                f.write(str(proc.pid))
        except Exception as e:
            raise PypeError(f"Failed to write pid file {pid_file}: {e}")
        return proc.wait()


def _parse_requirements(
    requirements: Dict[str, Any],
) -> Tuple[int, int, int, int]:
    """Return (cpus, mem_bytes, gpus, npus) from a requirements dict."""
    try:
        cpus = int(requirements.get("ncpu", 1))
    except ValueError, TypeError:
        cpus = 1
    try:
        mem = bases_format(requirements.get("mem", "1gb"), 1024)
    except ValueError, TypeError:
        mem = 1024**3
    try:
        gpus = int(requirements.get("gpu", 0))
    except ValueError, TypeError:
        gpus = 0
    try:
        npus = int(requirements.get("npu", 0))
    except ValueError, TypeError:
        npus = 0
    return cpus, mem, gpus, npus


# ===== Queue implementation =====


class ParallelQueue(BaseQueue):
    """Local execution queue via ProcessPoolExecutor.

    The parent process is the sole writer of job status to YAML:
      submitted → (running) → completed | failed | cancelled

    Workers only communicate via:
      - future return value  (exit code)
      - pid_q               (run_id, pid) put once at subprocess spawn
    """

    def __init__(self, log: Any):
        root_dir = os.path.dirname(log.__path__)
        runtime_file = PipelineLogDir(root_dir).runtime_yaml

        self.resource_manager = LocalResourceManager(
            MAX_CPU, MAX_MEM, MAX_GPU, MAX_NPU
        )
        self._executor = ProcessPoolExecutor(max_workers=MAX_CPU)
        # future -> (run_id, submission_id, cpus, mem, gpus, npus, log_dir)
        # submission_id serves as queue_id_guard — unique per submission attempt
        self._futures: Dict[Any, Tuple[str, str, int, int, int, int, str]] = {}
        self._pids: Dict[str, int] = {}  # run_id -> pid (for cancel)

        handler = ParallelCommandHandler(runtime_file=runtime_file, log=log)
        super().__init__(
            log,
            runtime_file,
            handler=handler,
            poll_interval=PYPE_QUEUE_POLL_INTERVAL,
        )

    def _initialize_queue(self) -> None:
        max_mem_gb = MAX_MEM / (1024**3)
        self.log.log.info(f"Max CPUs: {MAX_CPU}")
        self.log.log.info(f"Max Memory: {max_mem_gb:.2f} GB ({MAX_MEM} bytes)")
        if MAX_GPU is not None:
            self.log.log.info(f"Max GPUs: {MAX_GPU}")
        if MAX_NPU is not None:
            self.log.log.info(f"Max NPUs: {MAX_NPU}")
        self._save_queue_config_to_metadata(
            {
                "max_cpu": MAX_CPU,
                "max_mem": MAX_MEM,
                "max_gpu": MAX_GPU,
                "max_npu": MAX_NPU,
            }
        )
        self._initialize_api_watchers()

    def _cleanup_queue(self) -> None:
        self._cleanup_api_watchers()
        # All futures are done at this point; wait=True lets workers exit cleanly
        # before the executor is GC'd (avoids the management thread blocking exit).
        self._executor.shutdown(wait=True, cancel_futures=False)

    def _get_resource_manager(self) -> LocalResourceManager:
        return self.resource_manager

    def _get_ready_jobs_queue_specific(self):
        return self.scheduler.get_ready_jobs()

    def _submit_job(
        self, run_id: str, job_data: Dict[str, Any]
    ) -> Optional[str]:
        """Allocate resources, submit to executor, return submission_id as queue_id."""
        requirements = job_data.get("requirements", {})
        cpus, mem, gpus, npus = _parse_requirements(requirements)
        if not self.resource_manager.can_allocate(cpus, mem, gpus, npus):
            return None

        command = job_data.get("command", "")
        log_dir = QueueCommandHandler.extract_log_path(command)
        if log_dir is None:
            raise PypeError(
                f"Cannot extract --log path from command for {run_id}"
            )

        self.resource_manager.allocate(run_id, cpus, mem, gpus, npus)

        # submission_id is used as queue_id_guard: unique per attempt so a
        # resubmitted job's guard doesn't match a stale in-flight future.
        submission_id = generate_uid(8)[-8:]
        future = self._executor.submit(_run_command, run_id, command, log_dir)
        self._futures[future] = (
            run_id,
            submission_id,
            cpus,
            mem,
            gpus,
            npus,
            log_dir,
        )
        return submission_id

    def _on_job_terminal(self, run_id: str, status: str) -> None:
        """Release local resources when a job ends."""
        self.resource_manager.release(run_id)
        self._pids.pop(run_id, None)

    def _monitor_job_completion(self) -> None:
        """Poll pid files for running transitions, check futures for terminal transitions.

        Workers never write to YAML. All status writes happen here in the parent.
        Draining pid files before checking futures ensures we don't write RUNNING
        after a job has already been marked COMPLETED/FAILED.
        """
        resource_points: Dict[str, dict] = {}

        # Step 1: running transitions — check for .pid file appearance in log_dir.
        # The worker writes the PID to disk right after spawning its subprocess.
        # Polling a file avoids passing multiprocessing.Queue across pickle boundaries.
        for future, (frun_id, _, _, _, _, _, flog_dir) in list(
            self._futures.items()
        ):
            if future.done() or frun_id in self._pids:
                continue
            pid_file = QueueLogDir(flog_dir).pid_file
            if not os.path.isfile(pid_file):
                continue
            with open(pid_file) as f:
                pid = int(f.read().strip())
            # Only mark as seen after a successful RUNNING write.
            # On the first cycle after submission, self.scheduler.snap is stale
            # (still shows "pending") because _submit_ready_jobs wrote SUBMITTED
            # to YAML after the snap was loaded. Setting _pids unconditionally
            # here would cause all subsequent cycles to skip this block via the
            # `frun_id in self._pids` guard, leaving the status as "submitted" forever.
            snap_status = self.scheduler.snap.get(frun_id, {}).get("status")
            if snap_status == JobStatus.SUBMITTED.value:
                if self.runtime.update(
                    frun_id,
                    JobStatus.RUNNING.value,
                    pid=pid,
                    queue_id_guard=self.scheduler.snap.get(frun_id, {}).get(
                        "queue_id"
                    ),
                ):
                    self._pids[frun_id] = pid
                    self.log.log.debug(f"[RUNNING] {frun_id} (pid {pid})")

        # Step 1.5: resource polling for currently-running jobs
        for future, (frun_id, _, _, _, _, _, _) in list(self._futures.items()):
            if future.done() or frun_id not in self._pids:
                continue
            point = self._poll_running_job_resources(
                frun_id, self.scheduler.snap.get(frun_id, {})
            )
            if point:
                resource_points[frun_id] = point

        # Step 2: terminal transitions (futures that finished)
        for future in list(self._futures):
            if not future.done():
                continue
            run_id, submission_id, cpus, mem, gpus, npus, log_dir = (
                self._futures.pop(future)
            )

            point = self._poll_running_job_resources(
                run_id, self.scheduler.snap.get(run_id, {})
            )
            if point:
                resource_points[run_id] = point

            try:
                exit_code = future.result()
            except CancelledError:
                if self.runtime.update(
                    run_id,
                    JobStatus.CANCELLED.value,
                    queue_id_guard=submission_id,
                    error_msg="Cancelled",
                ):
                    self._on_job_terminal(run_id, "cancelled")
                continue
            except Exception as exc:
                if self.runtime.update(
                    run_id,
                    JobStatus.FAILED.value,
                    queue_id_guard=submission_id,
                    error_msg=str(exc),
                ):
                    self._on_job_terminal(run_id, "failed")
                    self._cascade_cancel_on_failure(run_id)
                continue

            if exit_code == 0:
                if self.runtime.update(
                    run_id,
                    JobStatus.COMPLETED.value,
                    queue_id_guard=submission_id,
                ):
                    self.log.log.debug(f"[COMPLETED] {run_id}")
                    self._on_job_terminal(run_id, "completed")
            elif exit_code in (-signal.SIGTERM, -signal.SIGKILL):
                if self.runtime.update(
                    run_id,
                    JobStatus.CANCELLED.value,
                    queue_id_guard=submission_id,
                    error_msg=f"Killed by signal {-exit_code}",
                ):
                    self._on_job_terminal(run_id, "cancelled")
                    self._cascade_cancel_on_failure(run_id)
            else:
                if self.runtime.update(
                    run_id,
                    JobStatus.FAILED.value,
                    queue_id_guard=submission_id,
                    error_msg=f"Exit code: {exit_code}",
                ):
                    self.log.log.error(f"[FAILED] {run_id}: exit {exit_code}")
                    self._on_job_terminal(run_id, "failed")
                    self._cascade_cancel_on_failure(run_id)

        self.runtime.batch_update_resources(resource_points)

    def _cascade_cancel_on_failure(self, failed_job_id: str) -> None:
        """Cancel dependent jobs: cancel futures for queued/running, mark pending in state."""
        to_cancel = cascade_cancel_dependents(
            self.runtime.read(), failed_job_id, self.log
        )
        if not to_cancel:
            return

        for run_id, queue_id, name in to_cancel:
            if queue_id:
                self._cancel_local(run_id)
                self.log.log.warning(f"[CASCADE CANCEL] {name} ({run_id})")
            else:
                self.runtime.update(
                    run_id,
                    JobStatus.CANCELLED.value,
                    error_msg=f"Dependency failed: {failed_job_id}",
                )
                self.log.log.info(f"[CASCADE CANCEL] {name} ({run_id})")

    def _cancel_local(self, run_id: str) -> None:
        """Cancel a local job: cancel its future (if queued) or SIGTERM its process."""
        for future, (frun_id, *_) in list(self._futures.items()):
            if frun_id == run_id:
                cancelled = future.cancel()
                if cancelled:
                    self._futures.pop(future, None)
                    self.resource_manager.release(run_id)
                break
        pid = self._pids.get(run_id)
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def get_handler(
    runtime_data: Optional[Dict[str, Any]] = None,
    runtime_file: Optional[str] = None,
) -> ParallelCommandHandler:
    """Get a handler for API/resume cancel operations."""
    return ParallelCommandHandler(runtime_file=runtime_file)


def execute(log: Any) -> None:
    """Execute all registered jobs with local resource management."""
    log.add_log("parallel_run")
    queuelog = log.programs_logs["parallel_run"]
    queuelog.log.info("=" * 80)
    queuelog.log.info("Parallel Queue Execution")
    queuelog.log.info("=" * 80)
    ParallelQueue(queuelog).execute()
