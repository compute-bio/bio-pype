"""Abstract base class for queue-specific command handlers.

This module defines the QueueCommandHandler interface that all queue
implementations must follow. Each queue system (parallel, SLURM, PBS, etc.)
provides its own handler subclass.

Queue implementations are discovered via PYPE_MODULES environment variable,
which points to a folder containing queue modules in <PYPE_MODULES>/queues/.

Each queue module is self-contained:
- Defines its own QueueCommandHandler subclass
- Implements BaseQueue orchestration
- Provides get_handler() function for handler instantiation

Example:
    # In pype/pype_modules/queues/parallel.py
    class ParallelCommandHandler(QueueCommandHandler):
        def submit_job(self, command, requirements):
            # Implementation
            pass

    # Resume or monitoring code imports from active PYPE_MODULES
    from queues.parallel import ParallelCommandHandler
    handler = ParallelCommandHandler(max_cpus=4, max_mem=8gb)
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
