"""A job that exits cleanly but leaves nothing reachable is not complete.

On the Scaleway backend a registry entry *is* an output's address: the file
lives inside a snapshot and nothing can reach it by path. The entries travel
back inside the job's rsynced logs, so a failed rsync loses the address, and
the snapshot with it.

Observed on a real run: `detect_objects_000` finished, its log rsync hit
`kex_exchange_identification: Connection reset by peer`, and the job was
recorded `completed` with an empty `snapshot_registry`. Ten minutes later
`generate_report` died on a missing file, three steps away from the cause, and
no resume could ever repair it because nothing would re-produce the output.
"""

import types
import unittest
from unittest import mock

from pype.pype_modules.queues.scaleway import ScalewayQueue
from pype.utils.runtime import JobStatus


def snippet_log(registry):
    """A stand-in for a SnippetLogDir that came back from the worker."""
    return types.SimpleNamespace(read_snapshot_registry=lambda: registry)


def queue(**over):
    q = ScalewayQueue.__new__(ScalewayQueue)
    q.log = types.SimpleNamespace(log=mock.Mock())
    q._working_registry = {}
    q._save_working_registry = mock.Mock()
    q._storage_api = mock.Mock()
    q.runtime = mock.Mock()
    q._cascade_cancel_on_failure = mock.Mock()
    for k, v in over.items():
        setattr(q, k, v)
    return q


class TestWhatCountsAsUnusable(unittest.TestCase):
    def test_logs_that_never_arrived_make_a_job_unusable(self):
        """The incident: no snippet log dir means no registry, and no address."""
        reason = queue()._unusable_outputs(None, None)
        self.assertIsNotNone(reason)
        self.assertIn("unreachable", reason)

    def test_a_snippet_that_harvested_nothing_is_fine(self):
        """Logs came back and hold no registry: a legitimate step with no outputs."""
        self.assertIsNone(
            queue()._unusable_outputs(snippet_log({}), {})
        )

    def test_an_empty_output_is_not_a_symptom(self):
        """detect_scenes writes 0-byte CSVs; erroring on those breaks real runs."""
        reg = {
            "/data/scenes.csv": {
                "snapshot_id": "snap-1",
                "in_snapshot_path": "data/scenes.csv",
                "size_bytes": 0,
            }
        }
        q = queue()
        self.assertIsNone(q._unusable_outputs(snippet_log(reg), reg))

    def test_a_registered_snapshot_that_cannot_be_read_is_unusable(self):
        reg = {
            "/data/a.bam": {
                "snapshot_id": "snap-gone",
                "in_snapshot_path": "data/a.bam",
            }
        }
        q = queue()
        q._storage_api.get_snapshot.side_effect = RuntimeError("404 not found")
        reason = q._unusable_outputs(snippet_log(reg), reg)
        self.assertIn("snap-gone", reason)

    def test_each_snapshot_is_checked_once(self):
        reg = {
            f"/data/f{i}.bam": {
                "snapshot_id": "snap-1",
                "in_snapshot_path": f"data/f{i}.bam",
            }
            for i in range(5)
        }
        q = queue()
        q._unusable_outputs(snippet_log(reg), reg)
        self.assertEqual(q._storage_api.get_snapshot.call_count, 1)


class TestRejectingACompletion(unittest.TestCase):
    def test_the_job_is_marked_failed(self):
        q = queue()
        result = q._reject_completion("RUN1", None, "logs never came back")
        self.assertEqual(result, JobStatus.FAILED)
        q.runtime.update.assert_called_once()
        self.assertEqual(
            q.runtime.update.call_args[0][1], JobStatus.FAILED.value
        )

    def test_dependents_are_cascaded_so_the_dag_stays_consistent(self):
        """Otherwise an arbitrary later step fails on a missing file."""
        q = queue()
        q._reject_completion("RUN1", None, "reason")
        q._cascade_cancel_on_failure.assert_called_once_with("RUN1")

    def test_unreachable_lines_are_removed_from_the_registry(self):
        """A resume must re-run the job, not trust an address that fails."""
        q = queue()
        q._working_registry = {
            "/data/a.bam": {"snapshot_id": "snap-gone"},
            "/data/keep.bam": {"snapshot_id": "snap-ok"},
        }
        q._reject_completion(
            "RUN1", {"/data/a.bam": {"snapshot_id": "snap-gone"}}, "gone"
        )
        self.assertNotIn("/data/a.bam", q._working_registry)
        self.assertIn("/data/keep.bam", q._working_registry)
        q._save_working_registry.assert_called_once()

    def test_nothing_is_saved_when_there_was_nothing_to_drop(self):
        q = queue()
        q._reject_completion("RUN1", None, "logs never came back")
        q._save_working_registry.assert_not_called()

    def test_the_reason_reaches_the_runtime_and_the_log(self):
        q = queue()
        q._reject_completion("RUN1", None, "logs never came back")
        self.assertIn(
            "logs never came back",
            q.runtime.update.call_args.kwargs["error_msg"],
        )
        self.assertTrue(q.log.log.error.called)


class TestTheTerminalPath(unittest.TestCase):
    """_on_job_terminal wires the two together for a completed job."""

    def terminal(self, snippet, registry):
        q = queue()
        q._instance_info = {"R": {"local_log_dir": "/tmp/x",
                                  "logs_collected": True}}
        q._cleanup_stranded_volumes = mock.Mock()
        q._finalize_instance = mock.Mock()
        with mock.patch(
            "pype.pype_modules.queues.scaleway.QueueLogDir"
        ) as qld:
            qld.return_value.find_snippet_log.return_value = snippet
            q._on_job_terminal("R", JobStatus.COMPLETED)
        return q

    def test_a_clean_job_stays_completed(self):
        reg = {"/data/a.bam": {"snapshot_id": "s1", "in_snapshot_path": "a"}}
        q = self.terminal(snippet_log(reg), reg)
        q.runtime.update.assert_not_called()
        self.assertEqual(
            q._finalize_instance.call_args[0][2], JobStatus.COMPLETED
        )
        self.assertEqual(q._working_registry, reg)

    def test_a_job_with_no_logs_is_finalized_as_failed(self):
        """The instance teardown must hear the corrected status too."""
        q = self.terminal(None, None)
        self.assertEqual(
            q._finalize_instance.call_args[0][2], JobStatus.FAILED
        )
        q._cascade_cancel_on_failure.assert_called_once_with("R")

    def test_a_failed_job_is_not_second_guessed(self):
        """Only a reported completion is worth checking."""
        q = queue()
        q._instance_info = {"R": {"local_log_dir": "/tmp/x",
                                  "logs_collected": True}}
        q._cleanup_stranded_volumes = mock.Mock()
        q._finalize_instance = mock.Mock()
        with mock.patch(
            "pype.pype_modules.queues.scaleway.QueueLogDir"
        ) as qld:
            qld.return_value.find_snippet_log.return_value = None
            q._on_job_terminal("R", JobStatus.FAILED)
        q.runtime.update.assert_not_called()
        q._cascade_cancel_on_failure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
