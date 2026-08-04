"""A resubmitted job must not destroy the record of why the last one failed.

A resubmission runs the *same* command with the same --log directory, so
stdout and stderr are truncated the moment the next attempt starts. The
runtime already files each finished run under previous_attempts; these tests
pin the matching move on disk, and the optional `attempt` that lets
get_snippet_logs read one back.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import yaml

from pype.pype_modules.queues.parallel import ParallelCommandHandler
from pype.utils.logs import QueueLogDir
from pype.utils.queue_commands import execute_command
from pype.utils.runtime import Runtime, _archive_job_attempt


class RotationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.log_dir = os.path.join(self.tmp_dir.name, "queue_log")
        os.makedirs(self.log_dir)
        self.qlog = QueueLogDir(self.log_dir)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def write_streams(self, stdout="out", stderr="err"):
        if stdout is not None:
            with open(self.qlog.stdout, "wt") as f:
                f.write(stdout)
        if stderr is not None:
            with open(self.qlog.stderr, "wt") as f:
                f.write(stderr)

    def job(self, **fields):
        entry = {
            "status": "failed",
            "queue_id": "1",
            "submitted_at": "t",
            "command": f"pype snippets --log {self.log_dir} foo",
        }
        entry.update(fields)
        return entry

    def read(self, path):
        with open(path) as f:
            return f.read()


class TestRotateStreams(RotationTestCase):
    def test_both_streams_move_and_are_reported(self):
        self.write_streams()
        self.assertEqual(self.qlog.rotate_streams(1), ["stdout", "stderr"])
        self.assertEqual(
            self.read(self.qlog.attempt_stream("stderr", 1)), "err"
        )
        self.assertEqual(
            self.read(self.qlog.attempt_stream("stdout", 1)), "out"
        )

    def test_the_live_name_is_freed(self):
        """The current attempt always keeps the plain name."""
        self.write_streams()
        self.qlog.rotate_streams(1)
        self.assertFalse(os.path.exists(self.qlog.stderr))

    def test_an_attempt_that_produced_nothing_reports_nothing(self):
        self.assertEqual(self.qlog.rotate_streams(1), [])

    def test_only_the_stream_that_exists_moves(self):
        self.write_streams(stdout=None)
        self.assertEqual(self.qlog.rotate_streams(1), ["stderr"])

    def test_the_lsf_banner_sidecar_is_not_a_collision(self):
        """LSF writes stderr.lsf next to stderr; .1 must not clash with it."""
        self.write_streams()
        with open(self.qlog.stderr + ".lsf", "wt") as f:
            f.write("banner")
        self.qlog.rotate_streams(1)
        self.assertEqual(self.read(self.qlog.stderr + ".lsf"), "banner")


class TestArchiveRotatesLogs(RotationTestCase):
    def test_archiving_keeps_this_attempt_and_records_it(self):
        self.write_streams(stderr="first failure")
        job = self.job()
        _archive_job_attempt(job)
        attempt = job["previous_attempts"][0]
        self.assertEqual(attempt["attempt"], 1)
        self.assertEqual(attempt["logs"], ["stdout", "stderr"])
        self.assertEqual(
            self.read(self.qlog.attempt_stream("stderr", 1)), "first failure"
        )

    def test_each_attempt_gets_its_own_suffix(self):
        self.write_streams(stderr="first")
        job = self.job()
        _archive_job_attempt(job)

        # The resubmission runs, fails, and is archived in turn.
        job.update(queue_id="2", submitted_at="t2", status="failed")
        self.write_streams(stderr="second")
        _archive_job_attempt(job)

        self.assertEqual(
            self.read(self.qlog.attempt_stream("stderr", 1)), "first"
        )
        self.assertEqual(
            self.read(self.qlog.attempt_stream("stderr", 2)), "second"
        )
        self.assertEqual(job["previous_attempts"][1]["attempt"], 2)

    def test_no_logs_key_when_the_attempt_wrote_nothing(self):
        job = self.job()
        _archive_job_attempt(job)
        self.assertNotIn("logs", job["previous_attempts"][0])

    def test_a_job_that_was_never_submitted_is_not_archived(self):
        """Unchanged behaviour: no submission, no attempt, no rotation."""
        self.write_streams()
        job = {"status": "pending", "command": "pype snippets --log /x foo"}
        _archive_job_attempt(job)
        self.assertNotIn("previous_attempts", job)
        self.assertTrue(os.path.exists(self.qlog.stderr))

    def test_a_command_without_a_log_path_is_harmless(self):
        job = self.job(command="pype snippets foo")
        _archive_job_attempt(job)
        self.assertEqual(job["previous_attempts"][0]["attempt"], 1)

    def test_rotation_happens_on_the_real_resubmit_path(self):
        """reset_to_pending is the call site that runs under Runtime's lock."""
        self.write_streams(stderr="first failure")
        runtime_file = os.path.join(self.tmp_dir.name, "pipeline_runtime.yaml")
        with open(runtime_file, "wt") as f:
            yaml.dump({"__pipeline_metadata__": {}, "AAAA": self.job()}, f)

        runtime = Runtime(runtime_file)
        runtime.reset_to_pending(["AAAA"])

        self.assertEqual(
            self.read(self.qlog.attempt_stream("stderr", 1)), "first failure"
        )
        job = runtime.read()["AAAA"]
        self.assertEqual(job["status"], "pending")
        self.assertEqual(
            job["previous_attempts"][0]["logs"], ["stdout", "stderr"]
        )

    def test_a_failed_rotation_warns_and_still_archives(self):
        """Losing a failed attempt's logs must not also lose the job."""
        self.write_streams()
        job = self.job()
        with mock.patch(
            "pype.utils.logs.os.replace", side_effect=OSError("read-only fs")
        ):
            with self.assertLogs("pype.runtime", level="WARNING") as caught:
                _archive_job_attempt(job)
        self.assertEqual(job["previous_attempts"][0]["attempt"], 1)
        self.assertNotIn("logs", job["previous_attempts"][0])
        self.assertIn("read-only fs", caught.output[0])


class TestGetSnippetLogsByAttempt(unittest.TestCase):
    """Reading back an attempt that a resubmission would have overwritten."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.log_dir = os.path.join(self.tmp_dir.name, "queue_log")
        os.makedirs(self.log_dir)
        self.qlog = QueueLogDir(self.log_dir)
        self.runtime_file = os.path.join(
            self.tmp_dir.name, "pipeline_runtime.yaml"
        )
        runtime = {
            "__pipeline_metadata__": {"queue_system": "parallel"},
            "AAAAAAAAAA": {
                "status": "running",
                "dependencies": [],
                "queue_id": "2",
                "command": f"pype snippets --log {self.log_dir} foo",
                "previous_attempts": [
                    {"attempt": 1, "status": "failed", "logs": ["stderr"]}
                ],
            },
        }
        with open(self.runtime_file, "wt") as f:
            yaml.dump(runtime, f)
        self.handler = ParallelCommandHandler(runtime_file=self.runtime_file)
        self.handler.runtime = Runtime(self.runtime_file)

        with open(self.qlog.stderr, "wt") as f:
            f.write("the attempt running now\n")
        with open(self.qlog.attempt_stream("stderr", 1), "wt") as f:
            f.write("why the first one died\n")

    def tearDown(self):
        self.tmp_dir.cleanup()

    def call(self, **message):
        return execute_command(
            self.handler,
            {
                "command_type": "get_snippet_logs",
                "message": json.dumps({"task_id": "AAAAAAAAAA", **message}),
            },
            self.runtime_file,
        )

    def test_no_attempt_reads_the_current_one(self):
        """An older UI sends no attempt and must be unaffected."""
        result = self.call()
        self.assertIn("the attempt running now", json.dumps(result))

    def test_the_current_attempt_reads_the_live_file(self):
        result = self.call(attempt=2)
        self.assertIn("the attempt running now", json.dumps(result))

    def test_an_earlier_attempt_reads_what_was_kept(self):
        result = self.call(attempt=1)
        self.assertIn("why the first one died", json.dumps(result))

    def test_an_attempt_with_nothing_kept_says_so(self):
        result = self.call(attempt=1, log_type="stdout")
        self.assertIn("No stdout kept for attempt 1", json.dumps(result))

    def test_a_nonsense_attempt_is_refused(self):
        result = self.call(attempt="../../etc/passwd")
        self.assertFalse(result["success"])
        self.assertIn("Invalid attempt", result["error"])

    def test_a_boolean_is_not_an_attempt(self):
        result = self.call(attempt=True)
        self.assertFalse(result["success"])


if __name__ == "__main__":
    unittest.main()
