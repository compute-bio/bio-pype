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

import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from time import sleep
from typing import Any, Dict, List, Optional, Tuple

import yaml

from pype.exceptions import CommandError
from pype.misc import generate_uid


class JobStatus(str, Enum):
    """Job status enumeration."""

    PENDING = "pending"
    SUBMITTED = "submitted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def yaml_dump(
    command: str,
    snippet_name: str,
    requirements: Dict[str, Any],
    dependencies: List[str],
    log: Any,
    profile: str,
) -> str:
    """Dump job configuration to YAML using SnippetRuntime for consistency.

    This function wraps the provided command in a pype snippets call
    and uses SnippetRuntime to generate the complete YAML structure.
    This ensures all queue modules (yaml_dump, slurm_mock, etc.) generate
    the same YAML format with all required fields.

    Args:
        command: Snippet command to execute
        snippet_name: Human-readable name for the job
        requirements: Resource requirements dict
        dependencies: List of job IDs this depends on
        log: Logger object
        profile: Profile name

    Returns:
        str: Job run_id
    """
    # Wrap command in pype snippets call (same as before)
    pype_exec = shutil.which("pype")
    if pype_exec is None:
        pype_exec = "%s -m pype.commands" % sys.executable
    wrapped_command = "%s --profile %s snippets --log %s %s" % (
        pype_exec,
        profile,
        log.__path__,
        command,
    )

    # Use SnippetRuntime for consistent YAML format with all fields
    # This ensures yaml_dump() produces the same format as slurm_mock.py
    runtime = SnippetRuntime(wrapped_command, log, profile)

    # Set the human-readable snippet name
    runtime.snippet_name = snippet_name

    # Build complete runtime structure with all required fields
    runtime.get_runtime(requirements, dependencies)

    # Log submission details
    log.log.info(f"Queue yaml_dump, snippet: {snippet_name}")
    log.log.info(f"Queue yaml_dump, command: {wrapped_command}")
    log.log.info(f"Queue yaml_dump, requirements: {requirements}")
    log.log.info(f"Queue yaml_dump, dependencies: {dependencies}")
    log.log.info(f"Queue yaml_dump, run ID: {runtime.run_id}")

    # Commit to YAML file with complete structure
    runtime.commit_runtime()

    sleep(1)
    return runtime.run_id


# ========== YAML Runtime Status Tracking ==========
# Minimal helpers for resume/skip logic and array job grouping


def get_job_status(runtime_file: str, run_id: str) -> Optional[str]:
    """Get status of a job from runtime YAML.

    Args:
        runtime_file: Path to pipeline_runtime.yaml
        run_id: Job run ID

    Returns:
        Status string ('pending', 'submitted', 'running', 'completed', 'failed')
        or None if job not found
    """
    if not os.path.isfile(runtime_file):
        return None

    with open(runtime_file, "rt") as f:
        runtime = yaml.safe_load(f)

    if runtime and run_id in runtime:
        return runtime[run_id].get("status", JobStatus.PENDING.value)
    return None


def should_skip_job(runtime_file: str, run_id: str) -> Tuple[bool, str]:
    """Check if job should be skipped (already completed).

    Args:
        runtime_file: Path to pipeline_runtime.yaml
        run_id: Job run ID

    Returns:
        Tuple of (should_skip: bool, reason: str)
    """
    status = get_job_status(runtime_file, run_id)
    if status == JobStatus.COMPLETED.value:
        return True, "Already completed in previous run"
    return False, ""


def update_job_status(runtime_file: str, run_id: str, status: str, **kwargs) -> None:
    """Update job status in runtime YAML.

    Args:
        runtime_file: Path to pipeline_runtime.yaml
        run_id: Job run ID to update
        status: New status ('pending', 'submitted', 'running', 'completed', 'failed')
        **kwargs: Additional fields to update (queue_id, error_msg, etc.)
    """
    if os.path.isfile(runtime_file):
        with open(runtime_file, "rt") as f:
            runtime = yaml.safe_load(f)
    else:
        runtime = {}

    if runtime and run_id in runtime:
        runtime[run_id]["status"] = status

        # Add timestamps
        if (
            status == JobStatus.SUBMITTED.value
            and "submitted_at" not in runtime[run_id]
        ):
            runtime[run_id]["submitted_at"] = datetime.now().isoformat()

        if status in (JobStatus.COMPLETED.value, JobStatus.FAILED.value):
            runtime[run_id]["completed_at"] = datetime.now().isoformat()

        # Update additional fields
        for key, value in kwargs.items():
            runtime[run_id][key] = value

        with open(runtime_file, "wt") as f:
            yaml.dump(runtime, f, default_flow_style=False)


def group_jobs_for_arrays(
    runtime_file: str, status_filter: str = JobStatus.PENDING.value
) -> Dict[Tuple, List[str]]:
    """Group jobs by dependencies + requirements for array submission.

    Groups jobs that have identical dependencies and requirements, allowing
    them to be submitted as array jobs to SLURM/PBS.

    Args:
        runtime_file: Path to pipeline_runtime.yaml
        status_filter: Only group jobs with this status (default: 'pending')

    Returns:
        Dict mapping (deps_tuple, reqs_tuple) -> list of run_ids

    Example:
        ```python
        groups = group_jobs_for_arrays("pipeline_runtime.yaml")
        for (deps, reqs), run_ids in groups.items():
            print(f"Group with {len(run_ids)} jobs")
            # Submit as array job
        ```
    """
    if not os.path.isfile(runtime_file):
        return {}

    with open(runtime_file, "rt") as f:
        runtime = yaml.safe_load(f)

    if not runtime:
        return {}

    groups = defaultdict(list)

    for run_id, job_data in runtime.items():
        # Only group jobs with matching status
        job_status = job_data.get("status", JobStatus.PENDING.value)
        if job_status != status_filter:
            continue

        # Create group key from requirements and dependencies
        deps = tuple(sorted(job_data.get("dependencies", [])))
        reqs_dict = job_data.get("requirements", {})
        reqs = tuple(sorted(reqs_dict.items())) if reqs_dict else ()

        group_key = (deps, reqs)
        groups[group_key].append(run_id)

    return dict(groups)


def get_ready_jobs(runtime_file: str) -> List[str]:
    """Get pending jobs whose dependencies are all completed.

    Args:
        runtime_file: Path to pipeline_runtime.yaml

    Returns:
        List of run_ids ready for submission
    """
    if not os.path.isfile(runtime_file):
        return []

    with open(runtime_file, "rt") as f:
        runtime = yaml.safe_load(f)

    if not runtime:
        return []

    ready = []

    for run_id, job_data in runtime.items():
        job_status = job_data.get("status", JobStatus.PENDING.value)
        if job_status != JobStatus.PENDING.value:
            continue

        # Check all dependencies are completed
        deps = job_data.get("dependencies", [])
        all_deps_done = all(
            runtime.get(dep, {}).get("status") == JobStatus.COMPLETED.value
            for dep in deps
        )

        if all_deps_done:
            ready.append(run_id)

    return ready


def is_pipeline_complete(runtime_file: str) -> bool:
    """Check if all jobs in pipeline are completed.

    Args:
        runtime_file: Path to pipeline_runtime.yaml

    Returns:
        True if all jobs have status 'completed'
    """
    if not os.path.isfile(runtime_file):
        return False

    with open(runtime_file, "rt") as f:
        runtime = yaml.safe_load(f)

    if not runtime:
        return False

    return all(
        job.get("status") == JobStatus.COMPLETED.value for job in runtime.values()
    )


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

    def get_runtime(
        self, requirements: Dict[str, Any], dependencies: List[str]
    ) -> None:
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

        # Check if this job already exists and is completed (resume scenario)
        if self.run_id in self.runtime:
            existing_status = self.runtime[self.run_id].get(
                "status", JobStatus.PENDING.value
            )
            if existing_status == JobStatus.COMPLETED.value:
                # Job already completed - don't reinitialize, keep existing entry
                return

        # Initialize or update job entry
        self.runtime[self.run_id] = {}
        self.runtime[self.run_id]["command"] = self.command
        self.runtime[self.run_id]["requirements"] = requirements
        self.runtime[self.run_id]["dependencies"] = dependencies
        self.runtime[self.run_id]["status"] = JobStatus.PENDING.value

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
            error_msg = "Command %s could not be submitted to the queue" % self.command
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

    def should_skip(self) -> Tuple[bool, str]:
        """Check if this job should be skipped (already completed).

        Used for resume functionality - allows pipelines to skip jobs
        that completed successfully in a previous run.

        Returns:
            Tuple of (should_skip: bool, reason: str)

        Example:
            ```python
            runtime = SnippetRuntime(command, log, profile)
            runtime.get_runtime(requirements, dependencies)

            should_skip, reason = runtime.should_skip()
            if should_skip:
                log.log.info(f"Skipping: {reason}")
                return runtime.run_id

            # Continue with submission...
            ```
        """
        if self.run_id in self.runtime:
            status = self.runtime[self.run_id].get("status", JobStatus.PENDING.value)
            if status == JobStatus.COMPLETED.value:
                return True, "Already completed in previous run"
        return False, ""

    def mark_submitted(self, queue_id: str) -> None:
        """Mark job as submitted with queue ID and update status.

        This is a convenience method that combines add_queue_id() with
        status tracking.

        Args:
            queue_id: The job ID assigned by the queue system.
        """
        self.runtime[self.run_id]["queue_id"] = queue_id
        self.runtime[self.run_id]["status"] = JobStatus.SUBMITTED.value
        self.runtime[self.run_id]["submitted_at"] = datetime.now().isoformat()

    def mark_completed(self) -> None:
        """Mark job as completed with timestamp."""
        self.runtime[self.run_id]["status"] = JobStatus.COMPLETED.value
        self.runtime[self.run_id]["completed_at"] = datetime.now().isoformat()

    def mark_failed(self, error_msg: str) -> None:
        """Mark job as failed with error message and timestamp.

        Args:
            error_msg: Description of the error that caused failure.
        """
        self.runtime[self.run_id]["status"] = JobStatus.FAILED.value
        self.runtime[self.run_id]["error_msg"] = error_msg
        self.runtime[self.run_id]["completed_at"] = datetime.now().isoformat()
