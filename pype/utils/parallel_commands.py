"""Local parallel execution command handler implementation.

This handler encapsulates all local parallel execution operations:
- Job queueing via multiprocessing.Queue
- Job status checking (via resource manager tracking)
- Job cancellation (release from resource tracking)
- Resource management (CPU/memory allocation)

Used by ParallelQueue and other modules needing parallel execution.
"""

from multiprocessing import Queue
from typing import Any, Dict, List, Optional, Tuple

from pype.utils.queue_commands import QueueCommandHandler


class LocalResourceManager:
    """Manage local CPU and memory resources for parallel execution.

    Tracks CPU and memory allocation for tasks running in the local
    multiprocessing pool to ensure resource constraints are respected.
    """

    def __init__(self, max_cpus: int, max_mem: int):
        """Initialize resource manager.

        Args:
            max_cpus: Maximum CPUs to use
            max_mem: Maximum memory in bytes
        """
        self.max_cpus = max_cpus
        self.max_mem = max_mem
        self.allocated = {}  # job_id -> (cpus, mem) mapping

    def can_allocate(self, cpus: int, mem: int) -> bool:
        """Check if we have CPU and memory available.

        Args:
            cpus: CPUs required for task
            mem: Memory required in bytes

        Returns:
            True if resources are available
        """
        used_cpu = sum(c for c, m in self.allocated.values())
        used_mem = sum(m for c, m in self.allocated.values())

        return used_cpu + cpus <= self.max_cpus and used_mem + mem <= self.max_mem

    def allocate(self, task_id: str, cpus: int, mem: int) -> None:
        """Reserve resources for a task.

        Args:
            task_id: Task identifier
            cpus: CPUs to allocate
            mem: Memory to allocate in bytes

        Raises:
            RuntimeError: If resources cannot be allocated
        """
        if not self.can_allocate(cpus, mem):
            raise RuntimeError(
                f"Cannot allocate {cpus} CPUs and {mem} bytes for {task_id}"
            )
        self.allocated[task_id] = (cpus, mem)

    def release(self, task_id: str) -> None:
        """Free resources used by a task.

        Args:
            task_id: Task identifier
        """
        if task_id in self.allocated:
            del self.allocated[task_id]

    def get_stats(self) -> Dict[str, Any]:
        """Get current resource utilization.

        Returns:
            Dict with CPU and memory statistics
        """
        used_cpu = sum(c for c, m in self.allocated.values())
        used_mem = sum(m for c, m in self.allocated.values())

        return {
            "used_cpus": used_cpu,
            "max_cpus": self.max_cpus,
            "pct_cpu": 100.0 * used_cpu / self.max_cpus if self.max_cpus > 0 else 0,
            "used_mem": used_mem,
            "max_mem": self.max_mem,
            "pct_mem": 100.0 * used_mem / self.max_mem if self.max_mem > 0 else 0,
            "running_tasks": len(self.allocated),
        }


class ParallelCommandHandler(QueueCommandHandler):
    """Local parallel execution command operations.

    Manages job execution via multiprocessing pool with CPU/memory constraints.
    Jobs are queued locally and executed in separate processes.
    """

    def __init__(
        self,
        max_cpus: int,
        max_mem: int,
        task_queue: Queue,
    ):
        """Initialize parallel command handler.

        Args:
            max_cpus: Maximum CPUs for local execution
            max_mem: Maximum memory in bytes for local execution
            task_queue: Multiprocessing Queue for queuing jobs
        """
        self.max_cpus = max_cpus
        self.max_mem = max_mem
        self.task_queue = task_queue
        self.resource_manager = LocalResourceManager(max_cpus, max_mem)
        self.running_jobs = {}  # job_id -> command mapping

    def submit_job(self, command: str, requirements: Dict[str, Any], run_id: str = None) -> Optional[str]:
        """Queue a job for local execution.

        Args:
            command: Command to execute
            requirements: Resource requirements (ncpu, mem)
            run_id: Pipeline run ID (used as job identifier for tracking)

        Returns:
            Job ID (run_id) for tracking, or None if submission failed
        """
        cpus, mem = self._get_task_requirements(requirements)

        # Check if resources are available
        if not self.resource_manager.can_allocate(cpus, mem):
            # Resources not available, skip for now
            return None

        # Use provided run_id or generate one if not provided (backward compatibility)
        if run_id is None:
            import uuid
            run_id = str(uuid.uuid4())[:8]

        try:
            # Allocate resources using run_id
            self.resource_manager.allocate(run_id, cpus, mem)

            # Queue the task for execution with dict format expected by worker
            task_data = {"command": command}
            self.task_queue.put((run_id, task_data))

            # Track running job
            self.running_jobs[run_id] = command

            return run_id  # Return run_id as "queue_id" for tracking

        except RuntimeError:
            return None

    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        """Check local job status.

        For local execution, the worker process updates status directly in YAML.
        We check if job is still running based on resource allocation.

        Args:
            queue_id: Job ID (run_id)

        Returns:
            (status, reason) tuple
        """
        # If job is in resource allocation, it's running or pending execution
        if queue_id in self.resource_manager.allocated:
            return ("running", None)

        # If we're tracking it but not allocated, it might be queued
        if queue_id in self.running_jobs:
            return ("running", None)

        # Job not found - it may have completed
        # Status will be updated by worker process to YAML
        return ("unknown", None)

    def cancel_job(self, queue_id: str) -> bool:
        """Cancel a local job (release resources).

        Note: Cannot actually kill a running process in multiprocessing,
        just release its resource allocation.

        Args:
            queue_id: Job ID

        Returns:
            True if successful
        """
        if queue_id in self.resource_manager.allocated:
            self.resource_manager.release(queue_id)

        if queue_id in self.running_jobs:
            del self.running_jobs[queue_id]

        return True

    def get_queue_load(self) -> int:
        """Get number of running tasks.

        Returns:
            Count of jobs currently running locally
        """
        return len(self.resource_manager.allocated)

    def query_job_resources(self, queue_id: str) -> Optional[Dict[str, Any]]:
        """Query resource usage for a job.

        Local execution doesn't track detailed resource usage.
        Could be enhanced with process monitoring (psutil).

        Args:
            queue_id: Job ID

        Returns:
            None (feature not available for local execution)
        """
        # Could enhance this with psutil to monitor process resources
        # For now, return None to indicate feature unavailable
        return None

    # ===== Private Helper Methods =====

    def _get_task_requirements(self, requirements: Dict[str, Any]) -> Tuple[int, int]:
        """Extract CPU and memory requirements from task.

        Args:
            requirements: Requirements dict with ncpu and mem

        Returns:
            Tuple of (cpus, mem_bytes)
        """
        from pype.misc import bases_format

        # Extract CPUs
        try:
            cpus = int(requirements.get("ncpu", 1))
        except (ValueError, TypeError):
            cpus = 1

        # Extract memory
        try:
            mem = bases_format(requirements.get("mem", "1gb"), 1024)
        except (ValueError, TypeError):
            mem = 1024**3  # Default 1GB

        return cpus, mem
