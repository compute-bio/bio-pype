"""Queue management system for bio_pype.

Handles job submission and monitoring across different queueing systems:
- Local execution
- PBS/Torque
- SLURM
- SGE/UGE
- Custom queue implementations

Key features:
- Queue selection and configuration
- Job dependency management
- Resource allocation
- Job status tracking
- Queue-specific command generation
- Runtime environment setup

Classes:
    SnippetRuntime: Helper for queue implementations

Functions:
    yaml_dump: Serialize job configuration
"""

import os
import sys
import yaml
import json
import shlex
import shutil
import subprocess
import fcntl
from typing import Dict, List, Any, Optional, Tuple
from dataclasses import dataclass, asdict, field
from pype.misc import generate_uid
from pype.exceptions import CommandError
from time import sleep
from datetime import datetime
from enum import Enum


class JobStatus(str, Enum):
    """Job status enumeration."""

    PENDING = "pending"
    SUBMITTED = "submitted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def _deserialize_with_status(data: Dict[str, Any]) -> Dict[str, Any]:
    """Helper for deserializing record objects with JobStatus field.

    Safely converts status string to JobStatus enum while preserving
    other dictionary fields.

    Args:
        data: Dictionary with 'status' field as string value

    Returns:
        Modified dictionary with status as JobStatus enum
    """
    data = data.copy()
    data["status"] = JobStatus(data["status"])
    return data


@dataclass
class JobRecord:
    """Individual job tracking record. replacing QueueJob

    Attributes:
        job_id: Unique pipeline job identifier
        queue_id: Queue system job ID (e.g., SLURM job ID)
        name: Human-readable job name
        status: Current job status
        command: Command to execute
        requirements: Resource requirements dict
        dependencies: List of job_ids this depends on
        group_id: Array job group identifier (if applicable)
        submitted_at: Timestamp of submission
        started_at: Timestamp of execution start
        completed_at: Timestamp of completion
        error_msg: Error message if failed
        stdout_log: Path to stdout log file
        stderr_log: Path to stderr log file
    """

    job_id: str
    name: str
    command: str
    requirements: Dict[str, Any] = field(default_factory=dict)
    dependencies: List[str] = field(default_factory=list)

    queue_id: Optional[str] = None
    status: JobStatus = JobStatus.PENDING
    group_id: Optional[str] = None
    submitted_at: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    error_msg: Optional[str] = None
    stdout_log: Optional[str] = None
    stderr_log: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> "JobRecord":
        """Create from dictionary (JSON deserialization)."""
        return JobRecord(**_deserialize_with_status(data))


@dataclass
class GroupRecord:
    """Array job group tracking.

    Attributes:
        group_id: Unique group identifier
        queue_id: Submitted queue array job ID
        job_ids: List of job_ids in this group
        deps: Tuple of group dependencies (from job grouping)
        reqs: Tuple of requirements (from job grouping)
        status: Overall group status
        submitted_at: Submission timestamp
        completed_at: Completion timestamp
    """

    group_id: str
    job_ids: List[str]
    deps: List[str] = field(default_factory=list)

    queue_id: Optional[str] = None
    status: JobStatus = JobStatus.PENDING
    submitted_at: Optional[str] = None
    completed_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> "GroupRecord":
        """Create from dictionary (JSON deserialization)."""
        return GroupRecord(**_deserialize_with_status(data))


def yaml_dump(command: str, snippet_name: str, requirements: Dict[str, Any], dependencies: List[str], log: Any, profile: str) -> str:
    pype_exec = shutil.which("pype")
    if pype_exec is None:
        pype_exec = "%s -m pype.commands" % sys.executable
    command = "%s --profile %s snippets --log %s %s" % (
        pype_exec,
        profile,
        log.__path__,
        command,
    )
    run_id = generate_uid(10)[-10:]
    log.log.info("Queue yaml_dump, command: %s" % command)
    log.log.info("Queue yaml_dump, requirements: %s" % requirements)
    log.log.info("Queue yaml_dump, dependencies: %s" % dependencies)
    log.log.info("Queue yaml_dump, run ID: %s_%s" % (snippet_name, run_id))
    root_dir = os.path.dirname(log.__path__)
    yaml_file = os.path.join(root_dir, "pipeline_runtime.yaml")
    if os.path.isfile(yaml_file):
        with open(yaml_file, "rt") as pipeline_runtime:
            runtime = yaml.safe_load(pipeline_runtime)
    else:
        runtime = {}
    runtime[run_id] = {}
    runtime[run_id]["command"] = command
    runtime[run_id]["requirements"] = requirements
    runtime[run_id]["dependencies"] = dependencies
    with open(yaml_file, "wt") as pipeline_runtime:
        yaml.dump(runtime, pipeline_runtime, default_flow_style=False)
    sleep(1)
    return run_id


class SnippetRuntime:
    """Helper class for building queue module implementations.

    Handles:
    - Command preparation
    - Job tracking
    - Resource management
    - Dependencies
    - Queue status

    This provides a standard interface that queue implementations
    can build upon to handle system-specific details.
    """

    def __init__(self, command: str, log: Any, profile: str):
        """Initialize runtime for a snippet.

        Args:
            command: Snippet command to execute
            log: Logger instance
            profile: Profile name/path

        Example queue implementation:
            ```python
            class PBSQueue(SnippetRuntime):
                def submit(self):
                    # PBS-specific submission logic
                    qsub_cmd = f"qsub -N {self.name} {self.get_resource_args()}"
                    job_id = self.submit_queue(qsub_cmd)
                    self.add_queue_id(job_id)
            ```
        """
        pype_exec = shutil.which("pype")
        self.log = log
        if pype_exec is None:
            pype_exec = "%s -m pype.commands" % sys.executable
        self.command = "%s --profile %s snippets --log %s %s" % (
            pype_exec,
            profile,
            self.log.__path__,
            command,
        )
        self.run_id = generate_uid(10)[-10:]
        self.runtime_dir = os.path.dirname(self.log.__path__)
        self.runtime_file = os.path.join(self.runtime_dir, "pipeline_runtime.yaml")
        self.submit_attempts = 0
        self.sleep = 1

    def get_runtime(self, requirements: Dict[str, Any], dependencies: List[str]) -> None:
        """Load or initialize the runtime configuration.

        Loads the existing runtime object from file if it exists, otherwise
        initializes a new runtime dictionary with the provided requirements
        and dependencies.

        Args:
            requirements: Dictionary specifying the snippet resource requirements.
            dependencies: List of job IDs this snippet depends on. The snippet
                will only run after these dependent jobs are terminated.
        """

        if os.path.isfile(self.runtime_file):
            with open(self.runtime_file, "rt") as pipeline_runtime:
                self.runtime = yaml.safe_load(pipeline_runtime)
        else:
            self.runtime = {}
        self.runtime[self.run_id] = {}
        self.runtime[self.run_id]["command"] = self.command
        self.runtime[self.run_id]["requirements"] = requirements
        self.runtime[self.run_id]["dependencies"] = dependencies

    def add_queue_id(self, queue_id: str) -> None:
        """Register a queue system job ID for this snippet.

        Use this method when the queue command is not submitted using
        submit_queue(), to manually register the job ID in the runtime object.

        Args:
            queue_id: The job ID assigned by the queue system.
        """

        self.runtime[self.run_id]["queue_id"] = queue_id

    def add_queue_commands(self, commands: List[str]) -> None:
        """Register the queue submission commands for this job.

        The commands will be executed in a pipeline, where the output of each
        command becomes the stdin of the next command in the list.

        Args:
            commands: List of shell commands to execute in order.
        """

        self.runtime[self.run_id]["queue_commands"] = commands

    def submit_queue(self, retry: int = 1) -> None:
        """Execute the queue submission commands and register the job ID.

        Runs the queue commands and extracts the resulting job ID from the
        output. Supports automatic retry on failure.

        Args:
            retry: Number of retry attempts on failure (default: 1).

        Raises:
            CommandError: If all submission attempts fail.
        """

        submit_cmd = []
        pipe_nr = 1
        self.log.log.info(
            "Process queue command line %s"
            % " | ".join(self.runtime[self.run_id]["queue_commands"])
        )
        for command in self.runtime[self.run_id]["queue_commands"]:
            if pipe_nr <= 1:
                submit_cmd.append(
                    subprocess.Popen(shlex.split(command), stdout=subprocess.PIPE)
                )
            else:
                submit_cmd.append(
                    subprocess.Popen(
                        shlex.split(command),
                        stdout=subprocess.PIPE,
                        stdin=submit_cmd[pipe_nr - 2].stdout,
                    )
                )
            pipe_nr += 1
        out = submit_cmd[pipe_nr - 2].communicate()[0]
        out = out.strip().decode("UTF-8")
        self.runtime[self.run_id]["queue_id"] = out
        sleep(self.sleep)
        self.submit_attempts += 1
        if not out and self.submit_attempts <= retry:
            self.log.log.info(
                "New attempt to submit the job on the queue, %i" % retry + 1
            )
            self.submit_queue(retry)
        if not out:
            error_msg = (
                "Command %s could not be submitted to the" " queue" % self.command
            )
            self.log.log.error(error_msg)
            raise CommandError(error_msg, command=self.command)
        self.log.log.info("Command result with job ID: %s" % out)

    def queue_depends(self) -> List[str]:
        """Get the list of queue job IDs this job depends on.

        Converts the internal runtime dependency IDs to queue system job IDs
        for proper dependency specification in queue submission.

        Returns:
            List of queue system job IDs that this job depends on.
        """

        dependencies = []
        for dep in self.runtime[self.run_id]["dependencies"]:
            dependencies.append(self.runtime[dep]["queue_id"])
        return dependencies

    def commit_runtime(self) -> None:
        """Persist the runtime configuration to file.

        Saves the current runtime dictionary to pipeline_runtime.yaml in the
        parent directory of the snippet log.
        """

        if self.runtime_file:
            with open(self.runtime_file, "wt") as pipeline_runtime:
                yaml.dump(self.runtime, pipeline_runtime, default_flow_style=False)

    def change_sleep(self, sleep_sec: int) -> None:
        """Set the sleep duration after queue submission.

        Configures the number of seconds to wait after submitting a job to the
        queue system. This delay is used in submit_queue().

        Args:
            sleep_sec: Number of seconds to sleep after submission.
        """

        self.sleep = sleep_sec


class Progress:
    """Pipeline progress tracker with resumable state.

    Manages job submission, status tracking, and serialization for
    resumable pipeline execution across different queue systems.

    Features:
        - Job and group tracking with status management
        - Dependency validation and resolution
        - Resume functionality for interrupted pipelines
        - Thread-safe file operations with locking
        - Integration with SnippetRuntime

    Example - Basic usage:
        ```python
        # Create or load progress tracker
        progress = Progress.load_or_create("pipeline.json", "my_pipeline")

        # Add jobs with dependencies
        progress.add_job("job1", "step1", "python step1.py", validate_deps=False)
        progress.add_job("job2", "step2", "python step2.py", dependencies=["job1"])

        # Submit and track
        progress.submit_job("job1", queue_id="12345")
        progress.save()

        # Update status
        progress.update_status("job1", JobStatus.RUNNING)
        progress.complete_job("job1")
        progress.save()
        ```

    Example - Resume functionality:
        ```python
        # Load existing progress
        progress = Progress.load("pipeline.json")

        if progress and progress.can_resume():
            # Get jobs ready to submit
            ready = progress.get_ready_jobs()
            for job_id in ready:
                queue_id = submit_to_queue(progress.get_job(job_id))
                progress.submit_job(job_id, queue_id)
            progress.save()
        ```

    Example - Integration with SnippetRuntime:
        ```python
        runtime = SnippetRuntime(command, log, profile)
        progress = Progress.from_runtime_dir(runtime.runtime_dir, "pipeline")

        # Add job from runtime
        progress.add_job(
            job_id=runtime.run_id,
            name="snippet_task",
            command=runtime.command,
        )
        ```
    """

    def __init__(self, pipeline_name: str, progress_file: Optional[str] = None):
        """Initialize progress tracker.

        Args:
            pipeline_name: Name of the pipeline
            progress_file: Path to JSON progress file (defaults to pipeline_name.json)
        """
        self.pipeline_name = pipeline_name
        self.progress_file = progress_file or f"{pipeline_name}.json"
        self.created_at = datetime.now().isoformat()
        self.updated_at = self.created_at
        self.is_resumed = False  # Track if this is a resumed run (loaded from existing file)

        self.jobs: Dict[str, JobRecord] = {}
        self.groups: Dict[str, GroupRecord] = {}
        self.job_to_group: Dict[str, str] = {}  # job_id -> group_id mapping

    # ========== Job Management ==========

    def add_job(
        self,
        job_id: str,
        name: str,
        command: str,
        requirements: Optional[Dict[str, Any]] = None,
        dependencies: Optional[List[str]] = None,
        validate_deps: bool = True,
    ) -> JobRecord:
        """Add a job to track.

        Args:
            job_id: Unique job identifier
            name: Human-readable name
            command: Command to execute
            requirements: Resource requirements
            dependencies: List of job IDs this depends on
            validate_deps: Whether to validate that dependencies exist (default True)

        Returns:
            The created JobRecord

        Raises:
            ValueError: If job_id already exists or dependencies are invalid
        """
        if job_id in self.jobs:
            raise ValueError(f"Job {job_id} already exists")

        deps = dependencies or []

        # Optionally validate dependencies exist
        if validate_deps and deps:
            missing = [dep for dep in deps if dep not in self.jobs]
            if missing:
                raise ValueError(
                    f"Job {job_id} has missing dependencies: {missing}. "
                    f"Add dependencies first or set validate_deps=False."
                )

        record = JobRecord(
            job_id=job_id,
            name=name,
            command=command,
            requirements=requirements or {},
            dependencies=deps,
        )
        self.jobs[job_id] = record
        self._update_timestamp()
        return record

    def submit_job(self, job_id: str, queue_id: str) -> None:
        """Record job submission to queue.

        Args:
            job_id: Pipeline job ID
            queue_id: Queue system job ID
        """
        if job_id not in self.jobs:
            raise ValueError(f"Job {job_id} not found")

        self.jobs[job_id].queue_id = queue_id
        self.jobs[job_id].status = JobStatus.SUBMITTED
        self.jobs[job_id].submitted_at = datetime.now().isoformat()
        self._update_timestamp()

    def update_status(
        self, job_id: str, status: JobStatus, error_msg: Optional[str] = None
    ) -> None:
        """Update job status.

        Args:
            job_id: Pipeline job ID
            status: New status
            error_msg: Error message if status is FAILED
        """
        if job_id not in self.jobs:
            raise ValueError(f"Job {job_id} not found")

        job = self.jobs[job_id]
        job.status = status

        if error_msg:
            job.error_msg = error_msg

        # Set timestamps based on status transitions
        if status == JobStatus.RUNNING and not job.started_at:
            job.started_at = datetime.now().isoformat()
        elif status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            if not job.completed_at:
                job.completed_at = datetime.now().isoformat()

        self._update_timestamp()

    def complete_job(self, job_id: str) -> None:
        """Mark job as completed."""
        self.update_status(job_id, JobStatus.COMPLETED)

    def fail_job(self, job_id: str, error_msg: str) -> None:
        """Mark job as failed with error message."""
        self.update_status(job_id, JobStatus.FAILED, error_msg)

    # ========== Array Job Groups ==========

    def add_group(
        self,
        group_id: str,
        job_ids: List[str],
        deps: Optional[List[str]] = None,
        validate: bool = True,
    ) -> GroupRecord:
        """Add an array job group.

        Args:
            group_id: Unique group identifier
            job_ids: List of job IDs in this group
            deps: List of group IDs this group depends on
            validate: Whether to validate job and dependency existence

        Returns:
            The created GroupRecord

        Raises:
            ValueError: If group exists, jobs don't exist, or deps are invalid
        """
        if group_id in self.groups:
            raise ValueError(f"Group {group_id} already exists")

        if validate:
            # Validate all jobs exist
            missing_jobs = [jid for jid in job_ids if jid not in self.jobs]
            if missing_jobs:
                raise ValueError(f"Group {group_id} has missing jobs: {missing_jobs}")

            # Validate all dependency groups exist
            dep_list = deps or []
            missing_deps = [dep for dep in dep_list if dep not in self.groups]
            if missing_deps:
                raise ValueError(
                    f"Group {group_id} has missing group dependencies: {missing_deps}"
                )

        record = GroupRecord(
            group_id=group_id,
            job_ids=job_ids,
            deps=deps or [],
        )
        self.groups[group_id] = record

        # Map individual jobs to group
        for job_id in job_ids:
            self.job_to_group[job_id] = group_id

        self._update_timestamp()
        return record

    def submit_group(self, group_id: str, queue_id: str) -> None:
        """Record array job group submission.

        Args:
            group_id: Group identifier
            queue_id: Queue array job ID
        """
        if group_id not in self.groups:
            raise ValueError(f"Group {group_id} not found")

        group = self.groups[group_id]
        group.queue_id = queue_id
        group.status = JobStatus.SUBMITTED
        group.submitted_at = datetime.now().isoformat()

        # Update all jobs in group
        for job_id in group.job_ids:
            self.jobs[job_id].queue_id = queue_id
            self.jobs[job_id].group_id = group_id
            self.jobs[job_id].status = JobStatus.SUBMITTED
            self.jobs[job_id].submitted_at = group.submitted_at

        self._update_timestamp()

    # ========== Queries ==========

    def get_jobs_by_status(self, status: JobStatus) -> List[str]:
        """Get all job IDs with given status.

        Args:
            status: JobStatus to filter by

        Returns:
            List of job IDs
        """
        return [jid for jid, job in self.jobs.items() if job.status == status]

    def get_job(self, job_id: str) -> Optional[JobRecord]:
        """Get job record by ID."""
        return self.jobs.get(job_id)

    def get_group(self, group_id: str) -> Optional[GroupRecord]:
        """Get group record by ID."""
        return self.groups.get(group_id)

    def get_job_group(self, job_id: str) -> Optional[str]:
        """Get the group ID for a job."""
        return self.job_to_group.get(job_id)

    def get_group_for_job(self, job_id: str) -> Optional[GroupRecord]:
        """Get the group record for a job."""
        group_id = self.job_to_group.get(job_id)
        return self.groups.get(group_id) if group_id else None

    def get_ready_jobs(self) -> List[str]:
        """Get pending jobs whose dependencies are all completed.

        Returns:
            List of job IDs ready for submission

        Raises:
            ValueError: If a job has dependencies that don't exist
        """
        ready = []
        for job_id, job in self.jobs.items():
            if job.status != JobStatus.PENDING:
                continue

            # Validate all dependencies exist
            missing_deps = [dep for dep in job.dependencies if dep not in self.jobs]
            if missing_deps:
                raise ValueError(
                    f"Job {job_id} has missing dependencies: {missing_deps}"
                )

            # Check if all dependencies are completed
            if all(
                self.jobs[dep].status == JobStatus.COMPLETED for dep in job.dependencies
            ):
                ready.append(job_id)

        return ready

    def get_stats(self) -> Dict[str, Any]:
        """Get pipeline execution statistics.

        Returns:
            Dictionary with counts and timing information
        """
        stats = {
            "total_jobs": len(self.jobs),
            "total_groups": len(self.groups),
        }

        for status in JobStatus:
            count = len(self.get_jobs_by_status(status))
            stats[f"{status.value}_jobs"] = count

        # Calculate timing statistics for completed jobs
        completed = self.get_jobs_by_status(JobStatus.COMPLETED)
        if completed:
            times = []
            for jid in completed:
                job = self.jobs[jid]
                if job.submitted_at and job.completed_at:
                    try:
                        duration = (
                            datetime.fromisoformat(job.completed_at)
                            - datetime.fromisoformat(job.submitted_at)
                        ).total_seconds()
                        times.append(duration)
                    except (ValueError, TypeError):
                        # Skip jobs with invalid timestamps
                        pass

            if times:
                stats["avg_job_time"] = sum(times) / len(times)
                stats["total_time"] = sum(times)
                stats["min_job_time"] = min(times)
                stats["max_job_time"] = max(times)

        return stats

    # ========== Serialization ==========

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "version": "1.0",
            "pipeline_name": self.pipeline_name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "jobs": {jid: job.to_dict() for jid, job in self.jobs.items()},
            "groups": {gid: group.to_dict() for gid, group in self.groups.items()},
            "job_to_group": self.job_to_group,
        }

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> "Progress":
        """Create from dictionary (JSON deserialization).

        Args:
            data: Dictionary representation of Progress

        Returns:
            Progress object

        Raises:
            ValueError: If version is incompatible
        """
        # Check version compatibility
        version = data.get("version", "1.0")
        if not version.startswith("1."):
            raise ValueError(f"Incompatible progress file version: {version}")

        progress = Progress(
            data["pipeline_name"], progress_file=None  # Will be set by load()
        )
        progress.created_at = data["created_at"]
        progress.updated_at = data["updated_at"]

        # Restore jobs
        for jid, job_data in data.get("jobs", {}).items():
            progress.jobs[jid] = JobRecord.from_dict(job_data)

        # Restore groups
        for gid, group_data in data.get("groups", {}).items():
            progress.groups[gid] = GroupRecord.from_dict(group_data)

        # Restore mappings
        progress.job_to_group = data.get("job_to_group", {})

        return progress

    def save(self, filepath: Optional[str] = None, use_lock: bool = True) -> None:
        """Save progress to JSON file with optional file locking.

        Args:
            filepath: Path to save to (defaults to self.progress_file)
            use_lock: Whether to use file locking for thread safety (default True)

        Note:
            File locking prevents concurrent writes from multiple processes.
            Set use_lock=False if running on a system without fcntl support (Windows).
        """
        filepath = filepath or self.progress_file
        self._update_timestamp()

        with open(filepath, "w") as f:
            if use_lock:
                try:
                    # Acquire exclusive lock
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                    try:
                        json.dump(self.to_dict(), f, indent=2)
                    finally:
                        # Release lock
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except (AttributeError, ImportError):
                    # fcntl not available (e.g., Windows), write without locking
                    json.dump(self.to_dict(), f, indent=2)
            else:
                json.dump(self.to_dict(), f, indent=2)

    @staticmethod
    def load(filepath: str) -> Optional["Progress"]:
        """Load progress from JSON file.

        Args:
            filepath: Path to JSON file

        Returns:
            Progress object, or None if file doesn't exist
        """
        if not os.path.exists(filepath):
            return None

        with open(filepath, "r") as f:
            data = json.load(f)

        progress = Progress.from_dict(data)
        progress.progress_file = filepath
        progress.is_resumed = True  # Mark as resumed since loaded from file
        return progress

    @staticmethod
    def load_or_create(
        filepath: str, pipeline_name: Optional[str] = None
    ) -> "Progress":
        """Load existing progress or create new instance.

        Args:
            filepath: Path to progress file
            pipeline_name: Pipeline name (required if creating new, ignored if loading)

        Returns:
            Loaded or new Progress object

        Raises:
            ValueError: If file doesn't exist and pipeline_name not provided
        """
        progress = Progress.load(filepath)
        if progress is not None:
            return progress

        if pipeline_name is None:
            raise ValueError(
                f"Progress file {filepath} doesn't exist and no pipeline_name provided"
            )

        return Progress(pipeline_name, progress_file=filepath)

    @staticmethod
    def from_runtime_dir(
        runtime_dir: str,
        pipeline_name: str,
        progress_filename: str = "pipeline_progress.json",
    ) -> "Progress":
        """Create or load progress tracker from a runtime directory.

        This is designed to integrate with SnippetRuntime's runtime_dir.

        Args:
            runtime_dir: Directory containing pipeline runtime files
            pipeline_name: Name of the pipeline
            progress_filename: Name of progress file (default: pipeline_progress.json)

        Returns:
            Progress object (loaded or newly created)

        Example:
            ```python
            runtime = SnippetRuntime(command, log, profile)
            progress = Progress.from_runtime_dir(
                runtime.runtime_dir,
                "my_pipeline"
            )
            ```
        """
        progress_file = os.path.join(runtime_dir, progress_filename)
        return Progress.load_or_create(progress_file, pipeline_name)

    # ========== Resume Functionality ==========

    def should_skip_job(
        self, job_id: str, check_files: bool = False
    ) -> Tuple[bool, str]:
        """Check if a job should be skipped during pipeline execution.

        This implements a two-layer skip strategy:
        1. Progress-based: Has this job completed successfully before?
        2. File-based: Do the result files exist? (optional, via check_files callback)

        Args:
            job_id: Job ID to check
            check_files: If True, only skip if job is COMPLETED. If False,
                        also skip CANCELLED jobs (useful for optional steps)

        Returns:
            Tuple of (should_skip: bool, reason: str)

        Example:
            ```python
            progress = Progress.load("pipeline.json")

            for job_id in all_jobs:
                should_skip, reason = progress.should_skip_job(job_id)

                if should_skip:
                    print(f"Skipping {job_id}: {reason}")
                    continue

                # Run the job
                run_job(job_id)
                progress.complete_job(job_id)
                progress.save()
            ```

        Integration with existing file-based skip logic:
            ```python
            # Two-layer approach
            should_skip, reason = progress.should_skip_job(job_id)

            if should_skip:
                print(f"Skipping {job_id} (Progress): {reason}")
            elif result_files_exist(job_id):
                print(f"Skipping {job_id} (Files exist)")
                # Optionally mark as completed in progress
                progress.complete_job(job_id)
                progress.save()
            else:
                # Run the job
                run_job(job_id)
                progress.complete_job(job_id)
                progress.save()
            ```
        """
        if job_id not in self.jobs:
            return False, "Job not tracked in progress"

        job = self.jobs[job_id]

        if job.status == JobStatus.COMPLETED:
            return True, "Already completed in previous run"

        if not check_files and job.status == JobStatus.CANCELLED:
            return True, "Job was cancelled (marked as skippable)"

        return False, ""

    def mark_completed_if_files_exist(
        self, job_id: str, file_check_func: callable
    ) -> bool:
        """Mark a job as completed if its result files exist.

        This bridges the gap between file-based and progress-based tracking.
        Useful for backfilling Progress from existing pipeline outputs.

        Args:
            job_id: Job ID to check
            file_check_func: Function that returns True if result files exist
                           Should take job_id as argument

        Returns:
            True if job was marked as completed, False otherwise

        Example:
            ```python
            def check_alignment_files(job_id):
                # Check if this job's output files exist
                return os.path.exists(f"{job_id}.bam")

            progress = Progress.load("pipeline.json")

            for job_id in progress.get_jobs_by_status(JobStatus.PENDING):
                if progress.mark_completed_if_files_exist(job_id, check_alignment_files):
                    print(f"Backfilled {job_id} - files already exist")

            progress.save()
            ```
        """
        if job_id not in self.jobs:
            return False

        job = self.jobs[job_id]

        # Only update if currently pending/failed
        if job.status in (JobStatus.PENDING, JobStatus.FAILED):
            if file_check_func(job_id):
                self.complete_job(job_id)
                return True

        return False

    def backfill_from_files(self, file_check_callbacks: Dict[str, callable]) -> int:
        """Backfill progress from existing files for multiple jobs.

        Useful when adopting Progress tracking on an existing pipeline
        that may have partial results.

        Args:
            file_check_callbacks: Dict mapping job_id to file-checking functions

        Returns:
            Number of jobs backfilled as completed

        Example:
            ```python
            progress = Progress.load("pipeline.json")

            # Define file checks for each job type
            checks = {
                "download": lambda jid: os.path.exists("data.tar.gz"),
                "align": lambda jid: os.path.exists("aligned.bam"),
                "sort": lambda jid: os.path.exists("sorted.bam"),
            }

            backfilled = progress.backfill_from_files(checks)
            print(f"Backfilled {backfilled} jobs from existing files")
            progress.save()
            ```
        """
        count = 0
        for job_id, check_func in file_check_callbacks.items():
            if self.mark_completed_if_files_exist(job_id, check_func):
                count += 1

        if count > 0:
            self._update_timestamp()

        return count

    def get_unfinished_jobs(self) -> List[str]:
        """Get all jobs that haven't completed successfully.

        Returns:
            List of job IDs in PENDING, SUBMITTED, RUNNING, or FAILED status
        """
        unfinished_statuses = {
            JobStatus.PENDING,
            JobStatus.SUBMITTED,
            JobStatus.RUNNING,
            JobStatus.FAILED,
        }
        return [
            jid for jid, job in self.jobs.items() if job.status in unfinished_statuses
        ]

    def get_failed_jobs(self) -> List[str]:
        """Get all jobs that failed.

        Returns:
            List of failed job IDs
        """
        return self.get_jobs_by_status(JobStatus.FAILED)

    def can_resume(self) -> bool:
        """Check if the pipeline can be resumed.

        Returns:
            True if there are unfinished jobs and no jobs are currently running
        """
        unfinished = self.get_unfinished_jobs()
        running = self.get_jobs_by_status(JobStatus.RUNNING)
        submitted = self.get_jobs_by_status(JobStatus.SUBMITTED)

        # Can resume if there are unfinished jobs but nothing actively running
        return unfinished and not running and not submitted

    def is_complete(self) -> bool:
        """Check if all jobs have completed successfully.

        Returns:
            True if all jobs are COMPLETED
        """
        return all(job.status == JobStatus.COMPLETED for job in self.jobs.values())

    def reset_failed_jobs(self) -> int:
        """Reset failed jobs to PENDING status for retry.

        Returns:
            Number of jobs reset
        """
        failed = self.get_failed_jobs()
        for job_id in failed:
            job = self.jobs[job_id]
            job.status = JobStatus.PENDING
            job.queue_id = None
            job.error_msg = None
            # Keep timestamps for history

        self._update_timestamp()
        return len(failed)

    def set_log_paths(
        self,
        job_id: str,
        stdout_log: Optional[str] = None,
        stderr_log: Optional[str] = None,
    ) -> None:
        """Set log file paths for a job.

        Args:
            job_id: Pipeline job ID
            stdout_log: Path to stdout log file
            stderr_log: Path to stderr log file
        """
        if job_id not in self.jobs:
            raise ValueError(f"Job {job_id} not found")

        if stdout_log:
            self.jobs[job_id].stdout_log = stdout_log
        if stderr_log:
            self.jobs[job_id].stderr_log = stderr_log

        self._update_timestamp()

    def validate_dependencies(self) -> Dict[str, List[str]]:
        """Validate all job dependencies.

        Returns:
            Dictionary mapping job IDs to lists of missing dependencies.
            Empty dict if all dependencies are valid.
        """
        invalid = {}
        for job_id, job in self.jobs.items():
            missing = [dep for dep in job.dependencies if dep not in self.jobs]
            if missing:
                invalid[job_id] = missing

        return invalid

    def _update_timestamp(self) -> None:
        """Update the last-modified timestamp."""
        self.updated_at = datetime.now().isoformat()
