"""Formal definition of the pype log folder structure with parsing utilities.

The hierarchy created by PypeLogger / ExtLog:

  {pipeline_log_dir}/                      PipelineLogDir
    {name}.log
    pipeline_runtime.yaml
    pipeline_outputs.tsv                   (optional)

    {queue_log_dir}/                       QueueLogDir  — one per snippet submission
      {name}.log
      stdout
      stderr
      .pid                                 parallel queue only

      {snippet_name}/                      SnippetLogDir  — created inside snippet process
        {snippet_name}.log
        profile.yaml
        resource_consumption.json
        resource_samples.json
        data_sizes.json
        input_manifest.json                inputs/outputs declared via Command.add_input/add_output
        snapshot_registry.json             optional (Scaleway)
        {chunk_log_dirs}/                  one per code chunk

Use QueueLogDir.from_command(command) to construct from a runtime YAML command string.
Use SnippetLogDir.completed_successfully() to determine clean termination from the log.
"""

import json
import os
import re
from datetime import datetime
from typing import Any, Optional

import yaml

_LOG_TS_RE = re.compile(
    r"^\w+\s*:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+)\s*:"
)

# ---------------------------------------------------------------------------
# Completion marker constants
#
# Defined here so snippets.py imports and uses them — any future rename is a
# single-point change and the parser never drifts from the writer.
# ---------------------------------------------------------------------------

SNIPPET_SUCCESS_MARKER = "executed successfully"
SNIPPET_VALIDATION_SKIPPED_MARKER = "Result file validation disabled"


class SnippetLogDir:
    """Log directory created by PypeLogger inside the snippet subprocess.

    Path: {queue_log_dir}/{snippet_name}/
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.name = os.path.basename(path)

    # --- file paths ---

    @property
    def pype_log(self) -> str:
        return os.path.join(self.path, f"{self.name}.log")

    @property
    def resource_consumption(self) -> str:
        return os.path.join(self.path, "resource_consumption.json")

    @property
    def resource_samples(self) -> str:
        return os.path.join(self.path, "resource_samples.json")

    @property
    def data_sizes(self) -> str:
        return os.path.join(self.path, "data_sizes.json")

    @property
    def input_manifest(self) -> str:
        return os.path.join(self.path, "input_manifest.json")

    @property
    def snapshot_registry(self) -> str:
        return os.path.join(self.path, "snapshot_registry.json")

    @property
    def profile(self) -> str:
        return os.path.join(self.path, "profile.yaml")

    # --- parsing ---

    def completed_successfully(self) -> bool:
        """Return True if the pype log contains a clean-completion marker.

        Checks for SNIPPET_SUCCESS_MARKER (snippet body returned cleanly) or
        SNIPPET_VALIDATION_SKIPPED_MARKER (result validation explicitly disabled,
        which is also a successful exit path).  These lines are written by pype
        itself, not by the underlying tool, so they are reliable status signals.
        """
        if not os.path.isfile(self.pype_log):
            return False
        try:
            with open(self.pype_log, "r", errors="replace") as f:
                for line in f:
                    if SNIPPET_SUCCESS_MARKER in line:
                        return True
                    if SNIPPET_VALIDATION_SKIPPED_MARKER in line:
                        return True
        except OSError:
            pass
        return False

    def start_time(self) -> Optional[str]:
        """Return the ISO timestamp of the first log line, or None if not found."""
        if not os.path.isfile(self.pype_log):
            return None
        try:
            with open(self.pype_log, "r", errors="replace") as f:
                for line in f:
                    m = _LOG_TS_RE.match(line)
                    if m:
                        ts = datetime.strptime(
                            m.group(1), "%Y-%m-%d %H:%M:%S,%f"
                        )
                        return ts.isoformat()
        except OSError:
            pass
        return None

    def completion_time(self) -> Optional[str]:
        """Return the ISO timestamp of the success log line, or None if not found.

        Parses the PypeLogger asctime format: 'INFO : 2026-06-01 15:10:49,333 : ...'
        Useful for setting completed_at to the actual job end time rather than
        the resume/sync time.
        """
        if not os.path.isfile(self.pype_log):
            return None
        try:
            with open(self.pype_log, "r", errors="replace") as f:
                for line in f:
                    if (
                        SNIPPET_SUCCESS_MARKER in line
                        or SNIPPET_VALIDATION_SKIPPED_MARKER in line
                    ):
                        m = _LOG_TS_RE.match(line)
                        if m:
                            ts = datetime.strptime(
                                m.group(1), "%Y-%m-%d %H:%M:%S,%f"
                            )
                            return ts.isoformat()
        except OSError:
            pass
        return None

    def read_resource_consumption(self) -> Optional[dict[str, Any]]:
        return _read_json(self.resource_consumption)

    def read_resource_samples(self) -> Optional[list[dict[str, Any]]]:
        return _read_json(self.resource_samples)

    def read_data_sizes(self) -> Optional[dict[str, Any]]:
        return _read_json(self.data_sizes)

    def read_input_manifest(self) -> Optional[dict[str, list[str]]]:
        return _read_json(self.input_manifest)

    def read_snapshot_registry(self) -> Optional[dict[str, Any]]:
        return _read_json(self.snapshot_registry)


class QueueLogDir:
    """Log directory created by log.add_log(queue_name) for a snippet submission.

    Path: {pipeline_log_dir}/{queue_submission_name}/
    Contains stdout/stderr from the queue subprocess and the snippet subdir.
    """

    def __init__(self, path: str) -> None:
        self.path = path

    @classmethod
    def from_command(cls, command: str) -> Optional["QueueLogDir"]:
        """Construct from a runtime YAML command string (extracts --log path)."""
        m = re.search(r"--log\s+(\S+)", command)
        return cls(m.group(1)) if m else None

    # --- file paths ---

    @property
    def stdout(self) -> str:
        return os.path.join(self.path, "stdout")

    @property
    def stderr(self) -> str:
        return os.path.join(self.path, "stderr")

    @property
    def pid_file(self) -> str:
        return os.path.join(self.path, ".pid")

    def attempt_stream(self, stream: str, attempt: int) -> str:
        """Path holding *stream* as it was left by a given attempt.

        The live attempt keeps the plain name, so every existing reader is
        unaffected and only a caller that asks for an earlier attempt needs to
        know these exist. The suffix cannot collide with LSF's `.lsf` banner
        sidecars, which are named after the stream too.
        """
        return os.path.join(self.path, f"{stream}.{attempt}")

    def rotate_streams(self, attempt: int) -> list[str]:
        """Move stdout/stderr aside so the next attempt cannot overwrite them.

        A resubmitted job runs the same command with the same --log directory,
        so without this the only record of why the previous attempt failed is
        truncated the moment the next one starts. Returns the streams actually
        kept, which is empty for a job whose attempt produced no output.

        Rename only, no compression: this runs under Runtime's lock, where a
        directory metadata operation is free and gzipping a large stderr would
        not be.
        """
        kept = []
        for stream in ("stdout", "stderr"):
            source = os.path.join(self.path, stream)
            if not os.path.isfile(source):
                continue
            os.replace(source, self.attempt_stream(stream, attempt))
            kept.append(stream)
        return kept

    @property
    def pipeline_log(self) -> "PipelineLogDir":
        return PipelineLogDir(os.path.dirname(self.path))

    # --- snippet subdir ---

    def snippet_log(self, snippet_name: str) -> SnippetLogDir:
        return SnippetLogDir(os.path.join(self.path, snippet_name))

    def find_snippet_log(self) -> Optional[SnippetLogDir]:
        """Return the single SnippetLogDir inside this queue dir, if exactly one exists."""
        try:
            subdirs = [
                d
                for d in os.listdir(self.path)
                if os.path.isdir(os.path.join(self.path, d))
            ]
        except OSError:
            return None
        if len(subdirs) == 1:
            return SnippetLogDir(os.path.join(self.path, subdirs[0]))
        return None

    # --- reading ---

    def read_stderr(self) -> str:
        return _read_text(self.stderr)

    def read_stdout(self) -> str:
        return _read_text(self.stdout)


class PipelineLogDir:
    """Top-level log directory created by PypeLogger for the pipeline run.

    Path: {logs_root}/{timestamp}_{uid}_{pipeline_name}/
    Contains pipeline_runtime.yaml and all queue submission subdirs.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.name = os.path.basename(path)

    # --- file paths ---

    @property
    def runtime_yaml(self) -> str:
        return os.path.join(self.path, "pipeline_runtime.yaml")

    @property
    def pipeline_outputs_tsv(self) -> str:
        return os.path.join(self.path, "pipeline_outputs.tsv")

    @property
    def coordinator_lock(self) -> str:
        return os.path.join(self.path, "coordinator.lock")

    @property
    def coordinator_resources(self) -> str:
        return os.path.join(self.path, "coordinator_resources.json")

    @property
    def pipeline_power_profile(self) -> str:
        return os.path.join(self.path, "pipeline_power_profile.yaml")

    @property
    def pype_log(self) -> str:
        return os.path.join(self.path, f"{self.name}.log")

    def read_runtime(self) -> dict[str, Any]:
        """Read and return pipeline_runtime.yaml as a plain dict.

        For read-only callers that need current state from disk (e.g. API
        progress reporting). Not a substitute for Runtime — use Runtime when
        you need in-memory state management and deferred writes.

        Raises FileNotFoundError if the file does not exist.
        """
        path = self.runtime_yaml
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Runtime YAML not found: {path}")
        with open(path, "rt") as f:
            return yaml.safe_load(f) or {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_json(path: str) -> Optional[Any]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _read_text(path: str) -> str:
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", errors="replace") as f:
            return f.read()
    except OSError:
        return ""
