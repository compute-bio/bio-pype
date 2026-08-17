"""Queue management system for bio_pype.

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

import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from inspect import signature
from time import sleep
from typing import Any, Optional

import yaml

from pype.__config__ import env_dict as PYPE_ENV_DICT
from pype.__config__ import env_vars as PYPE_ENV_VARS
from pype.argparse import ArgumentParser
from pype.exceptions import CommandError
from pype.misc import bases_format, generate_uid, get_module_method
from pype.utils.carbon import measured_fraction
from pype.utils.logs import PipelineLogDir, QueueLogDir
from pype.utils.runtime import (  # noqa: F401 — re-exported for backward compat
    EXECUTION_FIELDS,
    JobStatus,
    Runtime,
    _archive_job_attempt,
    read_json_from_log_subdirs,
)

_SNIPPET_MODULES: Optional[dict[str, Any]] = None


def register(
    command: str,
    snippet_name: str,
    requirements: dict[str, Any],
    dependencies: list[str],
    log: Any,
    profile: str,
    batch_id: Optional[str] = None,
) -> str:
    """Register a job in the execution plan (pipeline_runtime.yaml).

    Registration is identical for every queue, so queue modules re-export this
    rather than each carrying its own copy. A module only needs its own
    ``register`` if it genuinely records jobs differently.

    The snippet module list is loaded once, on first use rather than at import,
    because ``snippets_modules_list`` instantiates every snippet: too expensive
    to repeat per job, and loading it lazily means it is read after
    ``pype resume`` has restored PYPE_MODULES from the runtime file.
    """
    global _SNIPPET_MODULES
    if _SNIPPET_MODULES is None:
        from pype.utils.snippets import snippets_modules_list

        _SNIPPET_MODULES = snippets_modules_list({})
    return yaml_dump(
        command,
        snippet_name,
        requirements,
        dependencies,
        log,
        profile,
        batch_id,
        _SNIPPET_MODULES,
    )


def yaml_dump(
    command: str,
    snippet_name: str,
    requirements: dict[str, Any],
    dependencies: list[str],
    log: Any,
    profile: str,
    batch_id: Optional[str] = None,
    snippet_module: Optional[Any] = None,
) -> str:
    """Dump job configuration to YAML using SnippetRuntime for consistency.

    This function uses SnippetRuntime to generate the complete YAML structure
    including command wrapping. SnippetRuntime handles wrapping the command
    in a pype snippets call and generates the same YAML format as other
    queue modules (slurm_mock, etc.).

    Args:
        command: Bare snippet command to execute (e.g., "snippet_name --arg val")
        snippet_name: Human-readable name for the job
        requirements: Resource requirements dict
        dependencies: List of job IDs this depends on
        log: Logger object
        profile: Profile name
        batch_id: Optional batch identifier for grouping related jobs (batch_snippets only)

    Returns:
        str: Job run_id
    """
    # Use SnippetRuntime for consistent YAML format with all fields
    # SnippetRuntime handles command wrapping internally
    # This ensures yaml_dump() produces the same format as slurm_mock.py
    runtime = SnippetRuntime(command, log, profile)

    # Set the human-readable snippet name
    # runtime.snippet_name = snippet_name

    # Build complete runtime structure with all required fields
    runtime.get_runtime(requirements, dependencies)

    # Store friendly name in runtime for better progress display
    runtime.runtime[runtime.run_id]["name"] = snippet_name

    # Store batch_id if provided (used for grouping batch_snippet jobs into arrays)
    if batch_id:
        runtime.runtime[runtime.run_id]["batch_id"] = batch_id

    if snippet_module:
        runtime.add_snippet_description(runtime.command, snippet_module)
        log.log.info(
            f"Add snippet description for {snippet_name}:\n {runtime.runtime[runtime.run_id]['description']}"
        )

    # Log submission details
    log.log.info(f"Queue yaml_dump, snippet: {snippet_name}")
    log.log.info(f"Queue yaml_dump, command: {runtime.command}")
    log.log.info(f"Queue yaml_dump, requirements: {requirements}")
    log.log.info(f"Queue yaml_dump, dependencies: {dependencies}")
    log.log.info(f"Queue yaml_dump, run ID: {runtime.run_id}")
    if batch_id:
        log.log.info(f"Queue yaml_dump, batch_id: {batch_id}")

    # Commit to YAML file with complete structure
    runtime.commit_runtime()
    return runtime.run_id


def _restore_environment_from_yaml(yaml_file: str) -> int:
    """Restore PYPE_* environment variables from pipeline runtime YAML.

    This function reads the __pipeline_environment__ section from the runtime
    YAML and restores all environment variables. The YAML is authoritative -
    all variables are restored regardless of current environment settings.

    This must be called BEFORE importing pype modules that depend on PYPE_MODULES
    (like queues, snippets, etc.) to ensure the correct modules are loaded.

    Args:
        yaml_file: Path to pipeline_runtime.yaml file

    Returns:
        Number of environment variables restored

    Raises:
        FileNotFoundError: If YAML file doesn't exist
        ValueError: If YAML file is invalid
    """
    if not os.path.isfile(yaml_file):
        raise FileNotFoundError(f"Runtime YAML not found: {yaml_file}")

    try:
        with open(yaml_file, "rt") as f:
            runtime_data = yaml.safe_load(f) or {}
    except Exception as e:
        raise ValueError(f"Failed to parse runtime YAML: {e}")

    environment = runtime_data.get("__pipeline_environment__", {})

    if not environment:
        print(
            "Warning: No environment variables found in YAML (__pipeline_environment__ section missing)",
            file=sys.stderr,
        )
        return 0

    # YAML is authoritative - always restore
    # These are PYPE_* vars that define the pipeline environment
    for key, value in environment.items():
        os.environ[key] = value
    return len(environment)


def extract_snippet_name(command: str) -> Optional[str]:
    """Extract snippet name from pype command string.

    Command format: pype --profile X snippets --log Y SNIPPET_NAME --args...

    The snippet name is the first non-flag argument AFTER --log argument and its value.

    Args:
        command: Full pype command

    Returns:
        Snippet name or None
    """
    try:
        parts = command.split()
        snippets_idx = parts.index("snippets")

        # Find --log and skip it plus its value
        log_idx = None
        for i in range(snippets_idx + 1, len(parts)):
            if parts[i] == "--log":
                log_idx = i
                break

        if log_idx is not None:
            # Skip --log and its value, then get next non-flag argument
            for i in range(log_idx + 2, len(parts)):
                if not parts[i].startswith("-"):
                    return parts[i]
        else:
            # No --log, find first non-flag after snippets
            for i in range(snippets_idx + 1, len(parts)):
                if not parts[i].startswith("-"):
                    return parts[i]
    except (ValueError, IndexError) as e:
        logging.getLogger(__name__).warning(
            f"extract_snippet_name failed on command: {e}"
        )

    return None


def snippet_module_description(snippet_module: Any) -> str:
    """description from a snippet module.

    Args:
        snippet_module: A snippet module

    Returns:
        Description string or empty string
    """
    snippet_name = snippet_module.module_name
    # Case 1: .md snippet with mod dictionary
    if hasattr(snippet_module, "mod") and isinstance(snippet_module.mod, dict):
        description = snippet_module.mod.get("description", "")
        return os.linesep.join(
            [s for s in description.splitlines() if s.strip()]
        )

    # Case 2: .py snippet with add_parser function
    if hasattr(snippet_module, "add_parser"):
        temp_parser = ArgumentParser()
        temp_subparsers = temp_parser.add_subparsers()
        snippet_module.mod.add_parser(temp_subparsers, snippet_name)

        # Help is stored in _choices_actions
        for choice_action in temp_subparsers._choices_actions:
            if choice_action.dest == snippet_name:
                description = choice_action.help or ""
                return description

    return ""


def get_snippet_description(command: str, snippet_modules: Any) -> str:
    """Get description for a snippet.

    Args:
        command: command: Full pype command
        snippet_modules: The modules in the snippets folder

    Returns:
        Description string or empty string
    """

    snippet_name = extract_snippet_name(command)
    snippet_module = snippet_modules[snippet_name]
    return snippet_module_description(snippet_module)


def is_metadata_key(key: str) -> bool:
    """Check if a key in runtime data is metadata (not a job).

    Metadata entries start with '__' (e.g., '__pipeline_metadata__', '__pipeline_environment__').

    Args:
        key: Key from runtime dictionary

    Returns:
        True if key is metadata, False if it's a job entry
    """
    return Runtime.is_metadata_key(key)


def read_pipeline_runtime(yaml_file: str) -> dict[str, Any]:
    """Read pipeline_runtime.yaml from disk and return as a plain dict.

    For read-only callers (API progress reporting, resume). Does not construct
    a Runtime object — just a direct YAML parse via PipelineLogDir.

    Args:
        yaml_file: Path to pipeline_runtime.yaml

    Raises:
        FileNotFoundError: If the file does not exist.
    """
    return PipelineLogDir(os.path.dirname(yaml_file)).read_runtime()


def get_job_entries(runtime_data: dict[str, Any]) -> dict[str, Any]:
    """Get only job entries from runtime data, excluding metadata.

    Metadata entries are keys starting with '__' (e.g., '__pipeline_metadata__').

    Args:
        runtime_data: Complete runtime dictionary

    Returns:
        Dictionary containing only job entries (no metadata)
    """
    return {k: v for k, v in runtime_data.items() if not is_metadata_key(k)}


def load_queue_handler(
    queue_module: Any,
    queue_name: str,
    runtime_data: dict[str, Any],
    runtime_file: Optional[str] = None,
) -> Optional[Any]:
    """Load a queue command handler from a queue module.

    Retrieves the get_handler function from the queue module and uses it
    to instantiate a command handler for processing queue commands.

    Args:
        queue_module: The pype.pype_modules.queues module containing queue implementations
        queue_name: Name of the queue system (e.g., 'parallel', 'slurm')
        runtime_data: Pipeline runtime data to pass to handler initialization

    Returns:
        Queue command handler instance, or None if handler not found or fails to load

    Example:
        handler = load_queue_handler(PYPE_QUEUES, 'parallel', runtime_data)
        if handler:
            result = execute_command(handler, cmd, runtime_file)
    """
    try:
        # Get the get_handler function from the queue module
        get_handler_func = get_module_method(
            queue_module, queue_name, "get_handler"
        )
        if get_handler_func is None:
            return None

        # Instantiate the handler with runtime data. runtime_file is part of the
        # documented get_handler() interface but only some queues declare it
        # (parallel needs it to find the pid of a job it is asked to cancel;
        # without it _cancel_job_impl silently succeeds without killing
        # anything), so pass it only where it is accepted.
        if (
            runtime_file
            and "runtime_file" in signature(get_handler_func).parameters
        ):
            handler = get_handler_func(runtime_data, runtime_file=runtime_file)
        else:
            handler = get_handler_func(runtime_data)

        # BaseQueue injects this when a coordinator is driving the run. Standalone
        # callers (the listener daemon, resume helpers) get one here, otherwise
        # every command that reads job state fails on a missing attribute.
        if (
            handler is not None
            and runtime_file
            and not hasattr(handler, "runtime")
        ):
            handler.runtime = Runtime(runtime_file)

        return handler
    except Exception as e:
        logging.getLogger(__name__).warning(
            f"load_queue_handler failed for {queue_name!r}: {e}"
        )
        return None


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
        self.runtime_file = PipelineLogDir(self.runtime_dir).runtime_yaml
        self.submit_attempts = 0
        self.sleep = 1

    def get_runtime(
        self, requirements: dict[str, Any], dependencies: list[str]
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
                self.runtime = yaml.safe_load(pipeline_runtime) or {}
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

        # Inject non-default PYPE_* config vars and per-job requirements into the
        # command so workers receive the correct config regardless of how the queue
        # spawns them (shell-wrapped queues consume VAR=val natively; Popen-based
        # queues like parallel strip them into env= in _run_command).
        pype_env = {
            k: str(v)
            for k, v in PYPE_ENV_DICT.items()
            if k.startswith("PYPE_")
            and v is not None
            and v != PYPE_ENV_VARS[k]["default"]
        }
        pype_env["PYPE_SNIPPET_REQUIREMENTS"] = json.dumps(requirements)
        env_prefix = " ".join(
            f"{k}={shlex.quote(v)}" for k, v in sorted(pype_env.items())
        )
        if env_prefix:
            self.command = f"{env_prefix} {self.command}"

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

    def add_queue_commands(self, commands: list[str]) -> None:
        """Register the queue submission commands for this job.

        The commands will be executed in a pipeline, where the output of each
        command becomes the stdin of the next command in the list.

        Args:
            commands: List of shell commands to execute in order.
        """

        self.runtime[self.run_id]["queue_commands"] = commands

    def add_snippet_description(self, command, snippet_modules):
        description = get_snippet_description(command, snippet_modules)
        self.runtime[self.run_id]["description"] = os.linesep.join(
            [s for s in description.splitlines() if s.strip()]
        )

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
                    subprocess.Popen(
                        shlex.split(command), stdout=subprocess.PIPE
                    )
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
                f"New attempt to submit the job on the queue, retry: {retry + 1}"
            )
            self.submit_queue(retry)
        if not out:
            error_msg = (
                "Command %s could not be submitted to the queue" % self.command
            )
            self.log.log.error(error_msg)
            raise CommandError(error_msg, command=self.command)
        self.log.log.info("Command result with job ID: %s" % out)

    def commit_runtime(self) -> None:
        """Persist the runtime configuration to file.

        Saves the current runtime dictionary to pipeline_runtime.yaml in the
        parent directory of the snippet log.
        """

        if self.runtime_file:
            with open(self.runtime_file, "wt") as pipeline_runtime:
                yaml.dump(
                    self.runtime, pipeline_runtime, default_flow_style=False
                )

    def change_sleep(self, sleep_sec: int) -> None:
        """Set the sleep duration after queue submission.

        Configures the number of seconds to wait after submitting a job to the
        queue system. This delay is used in submit_queue().

        Args:
            sleep_sec: Number of seconds to sleep after submission.
        """

        self.sleep = sleep_sec

    def should_skip(self) -> tuple[bool, str]:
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
            status = self.runtime[self.run_id].get(
                "status", JobStatus.PENDING.value
            )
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
        """Mark job as completed with timestamp and data sizes if available."""
        self.runtime[self.run_id]["status"] = JobStatus.COMPLETED.value
        self.runtime[self.run_id]["completed_at"] = datetime.now().isoformat()

        # Try to read data sizes and resource consumption from log directory
        try:
            # Parse log path from command
            command = self.runtime[self.run_id].get("command", "")
            if "--log" in command:
                command_parts = command.split()
                log_index = command_parts.index("--log")
                if log_index + 1 < len(command_parts):
                    log_base_dir = command_parts[log_index + 1]

                    snippet_log = QueueLogDir(log_base_dir).find_snippet_log()
                    if snippet_log:
                        data_sizes = snippet_log.read_data_sizes()
                        if data_sizes:
                            self.runtime[self.run_id]["data_sizes"] = data_sizes
                        resource_consumption = (
                            snippet_log.read_resource_consumption()
                        )
                        if resource_consumption:
                            self.runtime[self.run_id][
                                "resource_consumption"
                            ] = resource_consumption
        except (ValueError, IndexError) as e:
            self.log.log.warning(
                f"mark_completed: failed to attach resource data for {self.run_id}: {e}"
            )

    def mark_failed(self, error_msg: str) -> None:
        """Mark job as failed with error message and timestamp.

        Args:
            error_msg: Description of the error that caused failure.
        """
        self.runtime[self.run_id]["status"] = JobStatus.FAILED.value
        self.runtime[self.run_id]["error_msg"] = error_msg
        self.runtime[self.run_id]["completed_at"] = datetime.now().isoformat()

        # Try to read resource data from log directory (mirrors mark_completed)
        try:
            command = self.runtime[self.run_id].get("command", "")
            if "--log" in command:
                command_parts = command.split()
                log_index = command_parts.index("--log")
                if log_index + 1 < len(command_parts):
                    log_base_dir = command_parts[log_index + 1]

                    snippet_log = QueueLogDir(log_base_dir).find_snippet_log()
                    if snippet_log:
                        data_sizes = snippet_log.read_data_sizes()
                        if data_sizes:
                            self.runtime[self.run_id]["data_sizes"] = data_sizes
                        resource_consumption = (
                            snippet_log.read_resource_consumption()
                        )
                        if resource_consumption:
                            self.runtime[self.run_id][
                                "resource_consumption"
                            ] = resource_consumption
        except (ValueError, IndexError) as e:
            self.log.log.warning(
                f"mark_failed: failed to attach resource data for {self.run_id}: {e}"
            )


# ========== Resource Management Abstraction ==========
# Queue-specific resource constraints are managed by implementations


class ResourceManager:
    """Abstract base class for managing queue-specific resource constraints.

    Each queue module subclasses this to enforce its resource model
    (local CPU/memory, SLURM quota, etc.).
    """

    def can_allocate(self, *args, **kwargs) -> bool:
        """Check if resources are available to allocate.

        Signature varies by queue system:
        - Local: can_allocate(cpus: int, mem: int) -> bool
        - SLURM quota: can_allocate(job_count: int) -> bool
        - PBS quota: can_allocate(job_count: int) -> bool

        Args:
            *args: Queue-specific allocation parameters
            **kwargs: Queue-specific options

        Returns:
            bool: True if resources are available, False otherwise
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement can_allocate()"
        )

    def allocate(self, *args, **kwargs) -> None:
        """Reserve resources for a task/job.

        Called when submitting a task. Queue system records the allocation.

        Args:
            *args: Queue-specific allocation parameters
            **kwargs: Queue-specific options
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement allocate()"
        )

    def release(self, *args, **kwargs) -> None:
        """Free up resources after task/job completes.

        Called when a task finishes successfully or fails.

        Args:
            *args: Task/job identifiers
            **kwargs: Queue-specific options
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement release()"
        )

    def get_stats(self) -> dict[str, Any]:
        """Return current resource utilization statistics.

        Used for logging and progress reporting.

        Returns:
            dict: Queue-specific statistics (e.g., CPU%, memory%, queue depth)
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement get_stats()"
        )


class JobCountQuotaManager(ResourceManager):
    """A ResourceManager whose only constraint is a cap on concurrent jobs.

    Subclasses implement get_current_queue_count(); everything else follows
    from it.  A scheduler-backed queue reads the count from the scheduler and
    leaves allocate/release as no-ops, while a queue that owns its own jobs
    keeps a counter (see counted_locally below).

    The arithmetic lives here rather than in each queue module because
    `pct_full` and `available_slots` are reported side by side in the progress
    output: three parallel copies is three chances for one of them to drift.
    """

    #: Subclasses that track their own jobs set this and get a thread-safe
    #: counter; scheduler-backed ones leave it False and answer from the
    #: scheduler, so allocate/release do nothing.
    counted_locally: bool = False

    def __init__(self, max_jobs: int):
        # Coerced because it arrives from two places that can both hand over a
        # string: PYPE_MAX_JOBS_IN_QUEUE, and `queue_config.max_jobs` read back
        # out of a resumed run's YAML. Every use of it here is arithmetic, and
        # a string got as far as `self.max_jobs - current` raising TypeError
        # inside the progress display, after the pipeline had already reported
        # itself complete.
        self.max_jobs = int(max_jobs)
        self._current = 0
        self._lock = threading.Lock()

    def get_current_queue_count(self) -> int:
        if not self.counted_locally:
            raise NotImplementedError(
                f"{self.__class__.__name__} must implement "
                f"get_current_queue_count()"
            )
        with self._lock:
            return self._current

    def can_allocate(self, job_count: int = 1) -> bool:
        return (self.max_jobs - self.get_current_queue_count()) >= job_count

    def allocate(self, *args, **kwargs) -> None:
        if self.counted_locally:
            with self._lock:
                self._current += 1

    def release(self, *args, **kwargs) -> None:
        if self.counted_locally:
            with self._lock:
                self._current = max(0, self._current - 1)

    def get_stats(self) -> dict[str, Any]:
        current = self.get_current_queue_count()
        return {
            "current_jobs": current,
            "max_jobs": self.max_jobs,
            "available_slots": self.max_jobs - current,
            "pct_full": (
                100.0 * current / self.max_jobs if self.max_jobs > 0 else 0
            ),
        }


def count_scheduler_jobs(argv: list[str], fallback: int) -> int:
    """Number of non-empty lines a scheduler's job listing prints.

    `fallback` is returned when the command times out or is missing, which is
    fail-safe only if the caller passes its own quota: an unreachable
    scheduler then reads as "at quota" and nothing new is submitted.
    """
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=5
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return fallback
    return len([line for line in result.stdout.split("\n") if line.strip()])


# ========== Common Queue Operations ==========
# Shared utility functions used by all queue implementations


def check_for_blocked_jobs(
    scheduler: Any,
    log: Any,
    resource_manager: Optional[ResourceManager] = None,
) -> tuple[bool, Optional[str], Optional[list[str]]]:
    """Check if pipeline has jobs that cannot make progress.

    Uses candidate job detection:
    - Candidate jobs = ready jobs (can start now) + running jobs (executing)
    - If candidate jobs < pending jobs, some jobs are blocked

    Args:
        scheduler: TaskScheduler instance
        log: Logger object
        resource_manager: Optional ResourceManager to check for resource-blocked jobs
                         (required for local execution, optional for others)

    Returns:
        Tuple of (has_blocked_jobs, diagnostic_message, blocked_job_ids)
    """
    stats = scheduler.get_stats()
    pending_count = stats["pending"]

    if pending_count == 0:
        return False, None, None

    # Calculate candidate jobs (jobs that can run or are running)
    ready_jobs = scheduler.get_ready_jobs()
    submitted_jobs = scheduler.get_submitted_jobs()
    candidate_count = len(ready_jobs) + len(submitted_jobs)

    # If candidate < pending, some jobs are blocked
    if candidate_count >= pending_count:
        return False, None, None

    blocked_count = pending_count - candidate_count

    # Analyze why jobs are blocked
    blocked_by_deps = scheduler.get_blocked_by_failed_deps()
    blocked_by_resources = []
    if resource_manager:
        blocked_by_resources = scheduler.get_blocked_by_resources(
            resource_manager
        )

    reason_lines = [
        "=" * 80,
        "WARNING: BLOCKED JOBS DETECTED",
        "=" * 80,
        "Pipeline has jobs that cannot make progress",
        f"  Pending jobs: {pending_count}",
        f"  Candidate jobs (ready + running): {candidate_count}",
        f"  Blocked jobs: {blocked_count}",
    ]

    all_blocked_ids = []

    # Report jobs blocked by failed dependencies
    if blocked_by_deps:
        blocked_by_deps_ids = [run_id for run_id, _, _ in blocked_by_deps]
        all_blocked_ids.extend(blocked_by_deps_ids)

        reason_lines.append("")
        reason_lines.append("Jobs blocked by failed dependencies:")
        for run_id, job_data, failed_deps in blocked_by_deps[
            :10
        ]:  # Show first 10
            job_name = job_data.get("name", run_id[:12])
            reason_lines.append(f"    - {job_name} (run_id: {run_id[:12]})")
            failed_dep_names = ", ".join([d[:12] for d in failed_deps])
            reason_lines.append(f"      Blocked by failed: {failed_dep_names}")

        if len(blocked_by_deps) > 10:
            reason_lines.append(f"    ... and {len(blocked_by_deps) - 10} more")

    # Report jobs blocked by impossible resources (if resource manager provided)
    if blocked_by_resources:
        blocked_by_resource_ids = [
            run_id for run_id, _, _, _ in blocked_by_resources
        ]
        all_blocked_ids.extend(blocked_by_resource_ids)

        reason_lines.append("")
        reason_lines.append("Jobs blocked by insufficient system resources:")
        for run_id, job_data, req_cpu, req_mem in blocked_by_resources[
            :5
        ]:  # Show first 5
            job_name = job_data.get("name", run_id[:12])
            req_mem_gb = req_mem / (1024**3)
            max_mem_gb = resource_manager.max_mem / (1024**3)
            reason_lines.append(f"    - {job_name} (run_id: {run_id[:12]})")
            reason_lines.append(
                f"      Requires: {req_cpu} CPUs, {req_mem_gb:.2f} GB memory"
            )
            reason_lines.append(
                f"      System max: {resource_manager.max_cpus} CPUs, {max_mem_gb:.2f} GB memory"
            )

        if len(blocked_by_resources) > 5:
            reason_lines.append(
                f"    ... and {len(blocked_by_resources) - 5} more"
            )

    reason_lines.append("=" * 80)

    reason = "\n".join(reason_lines)

    # De-duplicate blocked job IDs
    all_blocked_ids = list(set(all_blocked_ids))

    return True, reason, all_blocked_ids


def handle_graceful_shutdown(
    runtime: Any,
    log: Any,
    blocked_ids: Optional[list[str]] = None,
) -> None:
    """Handle graceful shutdown when pipeline is blocked.

    Marks blocked jobs as CANCELLED and logs shutdown message.

    Args:
        runtime: Runtime instance (or path string for backward compat)
        log: Logger object
        blocked_ids: List of job IDs that are blocked (optional)
    """
    log.log.warning("=" * 80)
    log.log.warning("GRACEFUL SHUTDOWN - NO MORE JOBS CAN RUN")
    log.log.warning("=" * 80)

    if blocked_ids:
        log.log.info(f"Marking {len(blocked_ids)} blocked jobs as CANCELLED")
        runtime.cancel_many(blocked_ids, "Blocked by pipeline stall")


def cascade_cancel_dependents(
    runtime_data: dict[str, Any],
    failed_job_id: str,
    log: Any,
) -> list[tuple[str, str, str]]:
    """Find all jobs that depend on a failed job (transitively) for cancellation.

    Builds a reverse dependency graph and finds all jobs that transitively
    depend on the failed job. Returns information needed to cancel them.

    Args:
        runtime_data: In-memory runtime snapshot (from Runtime.read())
        failed_job_id: ID of the job that failed
        log: Logger object

    Returns:
        List of tuples: (run_id, queue_id, job_name) for jobs to cancel
        Only includes jobs with queue_id (submitted/running jobs)
    """
    # Build reverse dependency graph: run_id -> list of run_ids that depend on it
    reverse_deps = {}
    for run_id, job_data in runtime_data.items():
        if is_metadata_key(run_id) or not isinstance(job_data, dict):
            continue

        dependencies = job_data.get("dependencies", [])
        for dep_id in dependencies:
            if dep_id not in reverse_deps:
                reverse_deps[dep_id] = []
            reverse_deps[dep_id].append(run_id)

    # Find all transitive dependents using BFS
    to_cancel = []
    visited = set()
    queue = [failed_job_id]

    while queue:
        current_id = queue.pop(0)
        if current_id in visited:
            continue
        visited.add(current_id)

        # Get all jobs that directly depend on current_id
        dependents = reverse_deps.get(current_id, [])
        for dep_run_id in dependents:
            if dep_run_id in visited:
                continue

            # Check if job is submitted or running (has queue_id)
            job_data = runtime_data.get(dep_run_id, {})
            status = job_data.get("status", "")
            queue_id = job_data.get("queue_id")
            job_name = job_data.get("name", dep_run_id[:12])

            if status in ("submitted", "running") and queue_id:
                to_cancel.append((dep_run_id, queue_id, job_name))
            elif status == "pending":
                # Pending jobs without queue_id - will be marked cancelled in YAML
                to_cancel.append((dep_run_id, None, job_name))

            # Continue traversing to find transitive dependents
            queue.append(dep_run_id)

    return to_cancel


def _accumulate_coverage(
    coverage_s: dict[str, float], co2: dict[str, Any]
) -> None:
    """Add one job's ``intensity_coverage`` into the pipeline-wide tally.

    A job written before coverage existed has none; its duration is booked as
    ``unknown`` so the totals still add up to the run rather than quietly
    shrinking the denominator.
    """
    coverage = co2.get("intensity_coverage")
    if isinstance(coverage, dict) and coverage:
        for kind, seconds in coverage.items():
            try:
                coverage_s[kind] = coverage_s.get(kind, 0.0) + float(seconds)
            except (TypeError, ValueError):
                continue
        return
    duration = co2.get("duration_seconds")
    if duration:
        coverage_s["unknown"] = coverage_s.get("unknown", 0.0) + float(duration)


def _write_pipeline_carbon_summary(
    runtime_file: str,
    runtime: dict[str, Any],
    log: Any,
    runtime_obj: Any,
) -> Optional[dict[str, Any]]:
    """Compute pipeline-level carbon and stall summary and write into __pipeline_metadata__.

    Rolls up per-job ``resource_consumption.co2`` and stall metrics across all job entries.
    Computes SCI (Software Carbon Intensity) as total_co2_g / total_gb_processed when
    data sizes are available.

    Args:
        runtime_file: Path to pipeline_runtime.yaml (fallback file write when runtime_obj absent).
        runtime: In-memory runtime dict snapshot used for computation.
        log: Logger object.
        runtime_obj: Runtime instance; when provided, uses update_metadata() (no file I/O).

    Returns:
        The summary dict written, or ``None`` if no data was available.
    """
    total_co2_g = 0.0
    total_energy_kwh = 0.0
    jobs_with_co2 = 0

    total_stall_seconds = 0.0
    total_duration_seconds = 0.0
    total_stall_episodes = 0
    jobs_with_stall = 0

    total_input_bytes = 0
    total_output_bytes = 0

    # Seconds of run time per intensity quality label, so the pipeline can
    # report how much of its footprint was measured rather than guessed.
    coverage_s: dict[str, float] = {}

    for key, job in runtime.items():
        if Runtime.is_metadata_key(key):
            continue
        if not isinstance(job, dict):
            continue

        rc = job.get("resource_consumption")
        if isinstance(rc, dict):
            co2 = rc.get("co2")
            if isinstance(co2, dict) and "co2_g" in co2:
                total_co2_g += co2.get("co2_g", 0.0)
                total_energy_kwh += co2.get("energy_kwh", 0.0)
                jobs_with_co2 += 1
                _accumulate_coverage(coverage_s, co2)

            dur = rc.get("duration_seconds", 0.0)
            stall_s = rc.get("stall_seconds", 0.0)
            if dur > 0:
                total_duration_seconds += dur
                total_stall_seconds += stall_s
                total_stall_episodes += rc.get("stall_episodes", 0)
                jobs_with_stall += 1

        ds = job.get("data_sizes")
        if isinstance(ds, dict):
            total_input_bytes += ds.get("input_size_bytes", 0)
            total_output_bytes += ds.get("output_size_bytes", 0)

    total_bytes = total_input_bytes + total_output_bytes
    total_gb = total_bytes / 1_073_741_824.0  # bytes → GiB

    # The coordinator is not a job entry, but it is a process that ran for the
    # whole pipeline. Its consumption used to be missing from the total, which
    # made every stretch with no snippet running look free.
    coordinator = runtime.get("__pipeline_metadata__", {}).get(
        "coordinator", {}
    )
    coordinator_co2 = (
        coordinator.get("co2") if isinstance(coordinator, dict) else None
    )
    coordinator_co2_g = 0.0
    if isinstance(coordinator_co2, dict):
        coordinator_co2_g = coordinator_co2.get("co2_g", 0.0)
        total_co2_g += coordinator_co2_g
        total_energy_kwh += coordinator_co2.get("energy_kwh", 0.0)
        _accumulate_coverage(coverage_s, coordinator_co2)

    summary: dict[str, Any] = {}

    if jobs_with_co2 > 0 or coordinator_co2_g:
        summary["total_co2_g"] = round(total_co2_g, 4)
        summary["total_energy_kwh"] = round(total_energy_kwh, 6)
        summary["jobs_with_co2"] = jobs_with_co2
        if coordinator_co2_g:
            summary["coordinator_co2_g"] = round(coordinator_co2_g, 4)
        if coverage_s:
            summary["intensity_coverage"] = {
                kind: round(seconds, 1)
                for kind, seconds in sorted(coverage_s.items())
            }
            summary["measured_fraction"] = round(
                measured_fraction(coverage_s), 4
            )
        if total_gb > 0:
            summary["sci_g_co2_per_gb"] = round(total_co2_g / total_gb, 4)
            summary["total_gb_processed"] = round(total_gb, 4)

    if jobs_with_stall > 0:
        overall_stall_ratio = (
            total_stall_seconds / total_duration_seconds
            if total_duration_seconds > 0
            else 0.0
        )
        summary["stall_ratio"] = round(overall_stall_ratio, 4)
        summary["stall_seconds"] = round(total_stall_seconds, 1)
        summary["stall_episodes"] = total_stall_episodes

    if not summary:
        return None

    runtime_obj.update_metadata(carbon=summary)
    runtime_obj.flush()

    return summary


def show_final_summary(
    scheduler: Any,
    progress_display: "ProgressDisplay",
    log: Any,
    total_jobs: int,
    runtime: Any = None,
) -> None:
    """Display final pipeline summary and job status table.

    Args:
        scheduler: Scheduler or TaskScheduler instance
        progress_display: ProgressDisplay instance
        log: Logger object
        total_jobs: Total number of jobs in pipeline
        runtime: Runtime instance (new path); if provided, refreshes from YAML
    """
    if runtime is not None:
        from pype.utils.scheduler import Scheduler as _NewScheduler

        full_snap = runtime.read()
        scheduler = _NewScheduler(full_snap)
        runtime_path = runtime._path
    else:
        # Legacy TaskScheduler path
        scheduler.reload()
        full_snap = scheduler.runtime
        runtime_path = getattr(scheduler, "runtime_file", None)

    log.log.info("Final job statuses:")
    jobs = scheduler.get_job_entries()
    stats = scheduler.get_stats()
    progress_display.show_pipeline_status(jobs, stats)

    final_stats = scheduler.get_stats()
    progress_display.show_summary(
        total_jobs=total_jobs,
        completed=final_stats["completed"],
        failed=final_stats["failed"],
        cancelled=final_stats.get("cancelled", 0),
    )

    carbon_summary = _write_pipeline_carbon_summary(
        runtime_path, full_snap, log, runtime_obj=runtime
    )
    if carbon_summary:
        progress_display.show_carbon_summary(carbon_summary)

    if final_stats["failed"] > 0 or final_stats.get("cancelled", 0) > 0:
        log.log.error(
            f"Pipeline completed with errors: "
            f"{final_stats['failed']} failed, {final_stats.get('cancelled', 0)} cancelled"
        )


def check_final_outputs(
    manifest_path: str, runtime_data: dict[str, Any], log: Any
) -> None:
    """Check existence of declared final outputs against runtime state.

    Logs warnings for:
    - completed step + missing file: integrity issue (deletion, failed scratch move)
    - failed step + present file: dangerous partial output that could corrupt downstream steps
    """
    import csv as _csv

    if not os.path.isfile(manifest_path):
        return

    with open(manifest_path, newline="") as f:
        rows = list(_csv.DictReader(f, delimiter="\t"))

    final_rows = [r for r in rows if r.get("final", "").lower() == "true"]
    if not final_rows:
        return

    runtime = runtime_data

    # Map job friendly name -> terminal status from runtime YAML
    name_to_status: dict[str, str] = {}
    for run_id, job_data in runtime.items():
        if is_metadata_key(run_id) or not isinstance(job_data, dict):
            continue
        name = job_data.get("name")
        status = job_data.get("status", "")
        if name:
            name_to_status[name] = status

    for row in final_rows:
        path = row.get("path", "")
        step = row.get("step_name", "")
        status = name_to_status.get(step, "unknown")
        exists = os.path.isfile(path)

        if status == JobStatus.COMPLETED.value and not exists:
            log.log.warning(
                f"INTEGRITY: final output missing after completed step '{step}': {path}"
            )
        elif status == JobStatus.FAILED.value and exists:
            log.log.warning(
                f"PARTIAL OUTPUT: file exists after failed step '{step}' — "
                f"downstream steps may consume corrupt data: {path}"
            )
