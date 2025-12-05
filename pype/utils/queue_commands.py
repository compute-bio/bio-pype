"""Abstract base class for queue-specific command handlers.

This module provides a unified interface for queue operations, allowing:
1. Different queue systems (SLURM, Torque, PBS, local) to implement custom logic
2. Other modules (resume, monitoring, analysis) to use queue commands uniformly
3. CommandWatcher to handle queue-specific operations from compute.bio

The handler abstracts away queue implementation details while providing
a common interface for job submission, monitoring, cancellation, and analysis.

Example:
    # Using a SLURM handler
    handler = SlurmCommandHandler(username="lgq442", account="my_account")
    job_id = handler.submit_job(command, requirements)
    status, reason = handler.check_job_status(job_id)
    handler.cancel_job(job_id)
    resources = handler.query_job_resources(job_id)

    # Resume module can use the same interface
    from pype.utils.queue_commands import get_queue_handler
    handler = get_queue_handler("slurm", username="lgq442")
    handler.cancel_job(queue_id)
"""

import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml


class QueueCommandHandler(ABC):
    """Abstract base for queue-specific operations.

    Subclasses implement queue-specific logic (SLURM, Torque, PBS, etc.).
    Generic operations (log handling) are provided here.

    All queue-specific logic is centralized in handler subclasses,
    making it easy to:
    - Add new queue systems
    - Use queue commands from other modules
    - Test queue-specific behavior in isolation
    """

    # ===== ABSTRACT METHODS - Queue-Specific Operations =====
    # Subclasses MUST implement these methods

    @abstractmethod
    def submit_job(self, command: str, requirements: Dict[str, Any]) -> Optional[str]:
        """Submit a job to the queue system.

        Args:
            command: Full command to execute (already wrapped/prepared)
            requirements: Resource requirements dict with keys:
                - ncpu: Number of CPUs (int)
                - mem: Memory requirement (str, e.g., "8gb")
                - time: Time limit (str, e.g., "02:00:00" or "1-12:00:00")
                - Other queue-specific keys (partition, account, etc.)

        Returns:
            Queue-specific job ID (e.g., SLURM job number, process ID)
            or None if submission failed

        Raises:
            Should NOT raise exceptions - log errors and return None
        """

    @abstractmethod
    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        """Check the status of a submitted job.

        Args:
            queue_id: Queue-specific job identifier

        Returns:
            Tuple of (status, reason) where:
            - status: One of 'running', 'pending', 'completed', 'failed', 'unknown'
            - reason: Optional explanation (e.g., "Exit code: 1", "Dependency pending")

        Notes:
            - Should handle both active and completed jobs
            - Return 'completed' for successfully finished jobs
            - Return 'failed' for jobs that exited with error or were killed
            - Return 'running' for active jobs
            - Return 'pending' for queued but not started jobs
            - Return 'unknown' if status cannot be determined
        """

    @abstractmethod
    def cancel_job(self, queue_id: str) -> bool:
        """Cancel a single job.

        Args:
            queue_id: Queue-specific job identifier

        Returns:
            True if cancellation was successful, False otherwise

        Notes:
            - Should handle already-completed jobs gracefully
            - Should NOT raise exceptions
        """

    @abstractmethod
    def get_queue_load(self) -> int:
        """Get current number of jobs in the queue.

        Returns:
            Number of jobs currently queued/running for this user
            Returns large number if query fails (fail-safe for quotas)

        Notes:
            - Used for quota enforcement and throttling decisions
            - Should include only jobs for this user/account
        """

    @abstractmethod
    def query_job_resources(self, queue_id: str) -> Optional[Dict[str, Any]]:
        """Query actual resource usage for a completed job.

        Args:
            queue_id: Queue-specific job identifier

        Returns:
            Dict with resource usage info:
            {
                'mem_used_gb': float,           # Actual memory used in GB
                'cpu_used': float,               # CPU time used
                'mem_efficiency': float,         # Percentage (0-100)
                'cpu_efficiency': float,         # Percentage (0-100)
                'time_elapsed': str,             # HH:MM:SS format
                'status': str,                   # Job state (COMPLETED, FAILED, etc.)
                'notes': str,                    # Any additional info
            }
            or None if query fails

        Notes:
            - Only works for completed jobs
            - Used for resource optimization and reporting
            - Can return None if feature not available for this queue type
        """

    def cancel_jobs(self, queue_ids: List[str]) -> bool:
        """Cancel multiple jobs (default: calls cancel_job for each).

        Override this for batch operations (e.g., scancel job1 job2 job3).

        Args:
            queue_ids: List of queue-specific job identifiers

        Returns:
            True if all cancellations succeeded, False if any failed
        """
        success = True
        for queue_id in queue_ids:
            if not self.cancel_job(queue_id):
                success = False
        return success

    # ===== CONCRETE METHODS - Queue-Naive Operations =====
    # Generic implementations that don't need to be overridden

    def handle_get_snippet_logs(
        self, runtime_file: Path, snippet_run_id: str, log_lines: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """Get logs for a specific snippet run (queue-naive).

        Reads logs from the filesystem based on the snippet run ID.
        Works with any queue system.

        Args:
            runtime_file: Path to pipeline_runtime.yaml
            snippet_run_id: ID of the snippet run to get logs for
            log_lines: Optional limit on number of lines to return

        Returns:
            Dict with:
            {
                'stdout': str,           # Stdout log content
                'stderr': str,           # Stderr log content
                'timestamp': str,        # When logs were accessed
            }
            or None if logs not found

        Notes:
            - Looks for logs in the standard location structure
            - Returns last N lines if log_lines specified
            - Can be safely overridden to customize log retrieval
        """
        try:
            # Load runtime to find job info
            with open(runtime_file, "r") as f:
                runtime_data = yaml.safe_load(f) or {}

            if snippet_run_id not in runtime_data:
                return None

            job_data = runtime_data[snippet_run_id]
            log_dir = job_data.get("log_dir") or job_data.get("log_path")

            if not log_dir or not Path(log_dir).exists():
                return None

            # Read stdout and stderr
            stdout_file = Path(log_dir) / "stdout"
            stderr_file = Path(log_dir) / "stderr"

            stdout_content = ""
            stderr_content = ""

            if stdout_file.exists():
                with open(stdout_file, "r") as f:
                    lines = f.readlines()
                    if log_lines:
                        lines = lines[-log_lines:]
                    stdout_content = "".join(lines)

            if stderr_file.exists():
                with open(stderr_file, "r") as f:
                    lines = f.readlines()
                    if log_lines:
                        lines = lines[-log_lines:]
                    stderr_content = "".join(lines)

            return {
                "stdout": stdout_content,
                "stderr": stderr_content,
                "timestamp": str(Path(log_dir).stat().st_mtime),
            }

        except Exception as e:
            # Log error but don't raise - fail gracefully
            return None

    def handle_stop_following_logs(self, snippet_run_id: str) -> bool:
        """Stop following logs for a snippet (queue-naive).

        Default implementation does nothing - override if needed.

        Args:
            snippet_run_id: ID of the snippet run to stop following

        Returns:
            True if successful, False otherwise

        Notes:
            - Used by CommandWatcher to stop active log streaming
            - Most queue systems don't need custom implementation
            - Can override for active log following features
        """
        # Default: no active log following to stop
        return True


# ===== Factory Pattern =====

def get_queue_handler(
    queue_type: str, **init_kwargs: Any
) -> QueueCommandHandler:
    """Factory function to get appropriate queue handler.

    Creates the right handler instance based on queue type.
    Used by modules that need to interact with queues without
    knowing the specific queue system in use.

    Args:
        queue_type: Type of queue system:
            - "parallel": Local parallel execution (core package)
            - "slurm": SLURM workload manager (requires custom installation)
            - "pbs": PBS/Torque queue system (custom)
            - "torque": Torque queue system (custom)
            - Other custom queue types
        **init_kwargs: Queue-specific initialization arguments
            For parallel: max_cpus, max_mem, task_queue
            For SLURM: username, account, partition, max_jobs
            etc.

    Returns:
        Appropriate QueueCommandHandler instance

    Raises:
        ValueError: If queue_type is not recognized or handler not available

    Example:
        # Resume module doesn't know which queue is in use
        handler = get_queue_handler("parallel", max_cpus=4, max_mem=8_000_000_000)
        handler.cancel_job(queue_id)

        # Or load from pipeline metadata
        metadata = load_pipeline_metadata(pipeline_path)
        queue_type = metadata.get("queue_type", "parallel")
        handler = get_queue_handler(queue_type)

    Notes:
        - Core queue types (parallel) are in pype/utils/
        - Custom queue types are in their respective modules (e.g., clutter/pype_test/queues/)
        - To use SLURM, you must be in an environment with slurm_commands available
    """
    if queue_type == "parallel":
        from pype.utils.parallel_commands import ParallelCommandHandler

        return ParallelCommandHandler(**init_kwargs)

    elif queue_type == "slurm":
        # SLURM handler is in custom modules, try to import it
        try:
            from clutter.pype_test.queues.slurm_commands import SlurmCommandHandler

            return SlurmCommandHandler(**init_kwargs)
        except ImportError:
            raise ValueError(
                f"SLURM handler not available. "
                f"SlurmCommandHandler must be in an environment with SLURM support."
            )

    # Add more queue types here as they're implemented
    # elif queue_type == "pbs":
    #     from custom_queues.pbs_commands import PBSCommandHandler
    #     return PBSCommandHandler(**init_kwargs)

    else:
        raise ValueError(
            f"Unknown queue type: {queue_type}. "
            f"Supported types: parallel (core), slurm (custom). "
            f"See get_queue_handler() for adding new queue types."
        )
