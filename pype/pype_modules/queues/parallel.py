"""Simplified parallel queue using handler-based architecture.

This is the minimal implementation showing how to use QueueCommandHandler.
All queue-specific logic is in ParallelCommandHandler.
All orchestration logic is in BaseQueue.
"""

import os
from multiprocessing import Pool, Queue
from typing import Any, Dict, List, Optional, Tuple

from pype.utils.parallel_commands import ParallelCommandHandler, LocalResourceManager
from pype.utils.queue_base import BaseQueue
from pype.utils.queues import update_job_status, yaml_dump

# Configuration
try:
    from pype.__config__ import PYPE_NCPU, PYPE_MEM
    from psutil import cpu_count, virtual_memory
    from pype.misc import bases_format

    if PYPE_NCPU:
        MAX_CPU = int(PYPE_NCPU)
    else:
        MAX_CPU = cpu_count()

    if PYPE_MEM:
        MAX_MEM = bases_format(PYPE_MEM, 1024)
    else:
        MAX_MEM = virtual_memory()[1]
except ImportError:
    MAX_CPU = 4
    MAX_MEM = 8 * 1024**3

POLL_INTERVAL = 1  # seconds


def _worker_process(queue: Queue, runtime_file: str, log_parent: Any) -> None:
    """Worker process that executes queued tasks.

    Args:
        queue: Multiprocessing queue with tasks
        runtime_file: Path to pipeline_runtime.yaml
        log_parent: Parent logger for status updates
    """
    import shlex
    import subprocess

    while True:
        task_id, task_data = queue.get(True)

        # Mark as running
        update_job_status(runtime_file, task_id, "running")

        # Execute command
        command_str = task_data["command"]
        command_list = shlex.split(command_str)

        # Extract log directory from command
        try:
            log_index = command_list.index("--log")
            log_path = command_list[log_index + 1]
        except (ValueError, IndexError):
            log_parent.log.error(
                f"Could not extract log path from command: {command_str}"
            )
            update_job_status(
                runtime_file, task_id, "failed", error_msg="Could not extract log path"
            )
            continue

        # Prepare stdout/stderr paths
        stdout = os.path.join(log_path, "stdout")
        stderr = os.path.join(log_path, "stderr")

        # Execute with output redirection
        try:
            with open(stdout, "wt") as out, open(stderr, "wt") as err:
                proc = subprocess.Popen(command_list, stdout=out, stderr=err)
                exit_code = proc.wait()

            # Update status based on exit code
            if exit_code == 0:
                update_job_status(runtime_file, task_id, "completed")
            else:
                update_job_status(
                    runtime_file, task_id, "failed", error_msg=f"Exit code: {exit_code}"
                )
        except Exception as e:
            update_job_status(runtime_file, task_id, "failed", error_msg=str(e))


class ParallelQueue(BaseQueue):
    """Local execution queue using multiprocessing with handler pattern.

    Minimal implementation:
    - Handler manages job submission to multiprocessing pool
    - BaseQueue handles all orchestration (submission loop, monitoring, blocking detection)
    - Only override queue-specific init/cleanup
    """

    def __init__(self, log: Any):
        """Initialize parallel queue with handler.

        Args:
            log: Logger object
        """
        root_dir = os.path.dirname(log.__path__)
        runtime_file = os.path.join(root_dir, "pipeline_runtime.yaml")

        # Create handler with local resources
        self.task_queue = Queue()
        handler = ParallelCommandHandler(MAX_CPU, MAX_MEM, self.task_queue)

        # Initialize multiprocessing pool (will execute _worker_process)
        self.pool = Pool(MAX_CPU, _worker_process, (self.task_queue, runtime_file, log))

        # Pass handler to BaseQueue - it will use default implementations
        super().__init__(log, runtime_file, handler=handler, poll_interval=POLL_INTERVAL)

    def _initialize_queue(self) -> None:
        """Initialize queue-specific resources and store config for resume."""
        # Store parallel execution configuration in metadata for resume pattern
        try:
            import yaml

            with open(self.runtime_file, "r") as f:
                runtime_data = yaml.safe_load(f) or {}

            if "__pipeline_metadata__" in runtime_data:
                # Store queue configuration so resume uses same settings
                runtime_data["__pipeline_metadata__"]["queue_config"] = {
                    "max_cpu": MAX_CPU,
                    "max_mem": MAX_MEM,
                }

                with open(self.runtime_file, "w") as f:
                    yaml.dump(runtime_data, f, default_flow_style=False, sort_keys=False)

                self.log.log.debug("Stored parallel configuration in metadata for resume")
        except Exception as e:
            self.log.log.debug(f"Could not store queue config in metadata: {e}")

    def _cleanup_queue(self) -> None:
        """Close multiprocessing pool."""
        if self.pool:
            self.pool.close()
            self.pool.terminate()

    def _get_ready_jobs_queue_specific(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Get jobs ready for local parallel execution.

        For local execution: Must wait for all dependencies to COMPLETE.
        Unlike SLURM, we cannot submit jobs with pending dependencies.

        Returns:
            List of (run_id, job_data) tuples ready to submit
        """
        return self.scheduler.get_ready_jobs()


def submit(
    command: str,
    snippet_name: str,
    requirements: Dict[str, Any],
    dependencies: list,
    log: Any,
    profile: str,
    batch_id: Optional[str] = None,
) -> str:
    """Queue a job for local execution.

    Args:
        command: Bare snippet command
        snippet_name: Human-readable job name
        requirements: Resource requirements dict
        dependencies: List of job IDs to depend on
        log: Logger object
        profile: Profile name
        batch_id: Optional batch identifier

    Returns:
        Job run_id
    """
    run_id = yaml_dump(
        command, snippet_name, requirements, dependencies, log, profile, batch_id
    )
    return run_id


def get_handler(runtime_data: Optional[Dict[str, Any]] = None) -> ParallelCommandHandler:
    """Get a handler for queue operations (job cancellation, status checking, etc.).

    Args:
        runtime_data: Optional pipeline runtime data dict (from resume/metadata).
                     If provided, uses configuration from pipeline metadata.
                     If None, uses current system configuration.

    Returns:
        ParallelCommandHandler instance configured with system resources
    """
    from multiprocessing import Queue

    # If runtime data provided, extract config from metadata
    if runtime_data:
        metadata = runtime_data.get("__pipeline_metadata__", {})
        config = metadata.get("queue_config", {})
        max_cpu = config.get("max_cpu", MAX_CPU)
        max_mem = config.get("max_mem", MAX_MEM)
    else:
        max_cpu = MAX_CPU
        max_mem = MAX_MEM

    task_queue = Queue()
    return ParallelCommandHandler(max_cpu, max_mem, task_queue)


def post_run(log: Any) -> None:
    """Execute all queued jobs with resource management.

    Args:
        log: Logger object
    """
    log.add_log("parallel_run")
    queuelog = log.programs_logs["parallel_run"]

    queuelog.log.info("=" * 80)
    queuelog.log.info("Parallel Queue Execution")
    queuelog.log.info("=" * 80)

    queue = ParallelQueue(queuelog)
    queue.post_run()
