"""Regression tests for the compute.bio API command surface.

The API is an untrusted input: it is a remote party telling a process that runs
as the pipeline owner what to do. These tests pin the two guarantees that make
that safe, so neither can be lost silently:

1. execute_command only reaches methods marked @api_command. An unrestricted
   getattr() exposes handler internals that take one argument and pass it to
   subprocess (_submit_to_slurm, _submit_to_lsf) — a dict is a valid argv
   sequence, so that is arbitrary command execution on the worker.
2. Identifiers from the API are resolved against this pipeline's own runtime
   state before anything acts on them.
"""

import json
import logging
import os
import shlex
import tempfile
import threading
import unittest
from unittest import mock

import yaml

from pype.pype_modules.queues.parallel import ParallelCommandHandler
from pype.pype_modules.queues.slurm import SlurmCommandHandler
from pype.utils import compute_bio_api
from pype.utils.compute_bio_api import CommandWatcher, ComputeBioAPIClient
from pype.utils.queue_commands import (
    _update_command_requirements,
    execute_command,
)
from pype.utils.runtime import Runtime


class APICommandTestCase(unittest.TestCase):
    """Shared fixture: a handler bound to a small three-job runtime."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.runtime_file = os.path.join(
            self.tmp_dir.name, "pipeline_runtime.yaml"
        )
        runtime = {
            "__pipeline_metadata__": {"queue_system": "parallel"},
            "AAAAAAAAAA": {
                "status": "completed",
                "dependencies": [],
                "queue_id": "1",
            },
            "BBBBBBBBBB": {
                "status": "failed",
                "dependencies": ["AAAAAAAAAA"],
                "queue_id": "2",
                "submitted_at": "t",
                "command": (
                    'PYPE_SNIPPET_REQUIREMENTS=\'{"mem": "8G"}\' '
                    "pype snippets --log /x foo"
                ),
            },
        }
        with open(self.runtime_file, "wt") as f:
            yaml.dump(runtime, f)
        self.handler = ParallelCommandHandler(runtime_file=self.runtime_file)
        self.handler.runtime = Runtime(self.runtime_file)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def call(self, command_type, message=None, handler=None):
        """Execute a command exactly as CommandWatcher would."""
        return execute_command(
            handler or self.handler,
            {
                "command_type": command_type,
                "message": json.dumps(message or {}),
            },
            self.runtime_file,
        )


class TestDispatchAllowlist(APICommandTestCase):
    """Only @api_command methods may be invoked from the API."""

    def test_subprocess_internals_are_unreachable(self):
        """The RCE case: argv smuggled in as JSON keys must never run.

        subprocess accepts any sequence and lists a dict as its keys, so
        _submit_to_slurm(data) would execute ["/bin/sh", "-c", ...].
        """
        marker = os.path.join(self.tmp_dir.name, "pwned")
        slurm = SlurmCommandHandler(username="tester")
        for command_type in ("_submit_to_slurm", "_submit_to_lsf"):
            result = self.call(
                command_type,
                {"/bin/sh": 0, "-c": 0, "touch %s" % marker: 0},
                handler=slurm,
            )
            self.assertFalse(result["success"])
            self.assertIn("Unknown command", result["error"])
        self.assertFalse(os.path.exists(marker))

    def test_unmarked_queue_methods_are_unreachable(self):
        """Internal cancel helpers act on any job of this user, not just ours."""
        for command_type in (
            "cancel_jobs",
            "_cancel_job_impl",
            "get_queue_load",
        ):
            result = self.call(command_type, {"99999": 0})
            self.assertFalse(result["success"])
            self.assertIn("Unknown command", result["error"])

    def test_dunder_attributes_are_unreachable(self):
        result = self.call("__class__")
        self.assertFalse(result["success"])
        self.assertIn("Unknown command", result["error"])

    def test_non_string_command_type_is_rejected(self):
        """getattr() raises TypeError on a non-string name; JSON allows one."""
        result = execute_command(
            self.handler,
            {"command_type": ["_submit_to_slurm"], "message": "{}"},
            self.runtime_file,
        )
        self.assertFalse(result["success"])

    def test_marked_commands_still_dispatch(self):
        self.assertTrue(self.call("push_progress")["success"])
        self.assertTrue(self.call("stop_following_logs")["success"])


class TestIdentifierValidation(APICommandTestCase):
    """Identifiers from the API are resolved against local runtime state."""

    def test_cancel_rejects_foreign_queue_id(self):
        """queue_id reaches scancel/bkill, which act on any job of this user."""
        result = self.call("cancel", {"queue_id": "99999"})
        self.assertFalse(result["success"])
        self.assertIn("does not belong to this pipeline", result["error"])

    def test_cancel_accepts_owned_queue_id(self):
        result = self.call("cancel", {"queue_id": "2"})
        self.assertNotIn("does not belong", result.get("error", ""))

    def test_metadata_sections_are_not_job_entries(self):
        """__pipeline_metadata__ is a dict and would otherwise take mutations."""
        result = self.call(
            "edit_job_resources",
            {"run_id": "__pipeline_metadata__", "resources": {"mem": "1G"}},
        )
        self.assertFalse(result["success"])
        self.assertIn("not found", result["error"])
        self.assertNotIn(
            "requirements", self.handler.runtime.read()["__pipeline_metadata__"]
        )

    def test_unknown_run_id_is_rejected(self):
        for command_type in ("resubmit_job", "edit_job_resources"):
            result = self.call(
                command_type, {"run_id": "NOPE", "resources": {"mem": "1G"}}
            )
            self.assertFalse(result["success"])
            self.assertIn("not found", result["error"])

    def test_resources_must_be_flat_scalars(self):
        """Values land in a command line and in queue submission flags."""
        bad = [
            {"mem": {"nested": 1}},
            {"mem": ["a", "b"]},
            {"me m;": "1G"},
            {},
        ]
        for resources in bad:
            result = self.call(
                "edit_job_resources",
                {"run_id": "BBBBBBBBBB", "resources": resources},
            )
            self.assertFalse(result["success"], resources)

    def test_invalid_log_type_is_rejected(self):
        result = self.call(
            "get_snippet_logs",
            {"task_id": "BBBBBBBBBB", "log_type": "../../etc/passwd"},
        )
        self.assertFalse(result["success"])
        self.assertIn("Invalid log_type", result["error"])


class TestLegitimateOperationsUnaffected(APICommandTestCase):
    """The validation must not change behaviour for well-formed commands."""

    def test_resubmit_with_resources(self):
        result = self.call(
            "resubmit_job",
            {"run_id": "BBBBBBBBBB", "resources": {"mem": "32G", "time": "4h"}},
        )
        self.assertTrue(result["success"])
        job = self.handler.runtime.read()["BBBBBBBBBB"]
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["requirements"], {"mem": "32G", "time": "4h"})
        self.assertIn('"mem": "32G"', job["command"])

    def test_repeated_resubmit_is_still_rejected(self):
        """Double tap on the UI must not reset an already-pending job."""
        self.assertTrue(
            self.call("resubmit_job", {"run_id": "BBBBBBBBBB"})["success"]
        )
        second = self.call("resubmit_job", {"run_id": "BBBBBBBBBB"})
        self.assertFalse(second["success"])
        self.assertIn("expected failed or cancelled", second["error"])

    def test_edit_job_resources(self):
        result = self.call(
            "edit_job_resources",
            {"run_id": "AAAAAAAAAA", "resources": {"ncpu": 16}},
        )
        self.assertTrue(result["success"])
        self.assertEqual(
            self.handler.runtime.read()["AAAAAAAAAA"]["requirements"],
            {"ncpu": 16},
        )


class TestCommandRequirementsRewrite(unittest.TestCase):
    """Rewriting PYPE_SNIPPET_REQUIREMENTS is how an edited ncpu or mem reaches
    the job, so it has to survive values that mean something to re.sub."""

    COMMAND = (
        'PYPE_SNIPPET_REQUIREMENTS=\'{"mem": "8G"}\' '
        "pype snippets --log /x foo"
    )

    def requirements_of(self, command):
        token = shlex.split(command)[0]
        return json.loads(token.split("=", 1)[1])

    def test_override_reaches_the_command(self):
        out = _update_command_requirements(
            self.COMMAND, {"mem": "32G", "ncpu": 8}
        )
        self.assertEqual(self.requirements_of(out), {"mem": "32G", "ncpu": 8})

    def test_variable_is_injected_when_absent(self):
        out = _update_command_requirements(
            "pype snippets --log /x foo", {"ncpu": 4}
        )
        self.assertEqual(self.requirements_of(out), {"ncpu": 4})

    def test_backslash_values_are_not_reinterpreted(self):
        """A string replacement would expand these; a callable one must not.

        The path case is the nastier one: it stays valid JSON, so nothing
        fails, but \\t and \\n become a tab and a newline in the value.
        """
        for value in (r"C:\tmp\new", r"\g<0>", r"\1", "back\\\\slash"):
            out = _update_command_requirements(self.COMMAND, {"scratch": value})
            self.assertEqual(
                self.requirements_of(out)["scratch"],
                value,
                f"value {value!r} was altered in transit",
            )

    def test_invalid_group_reference_does_not_break_the_command(self):
        out = _update_command_requirements(
            self.COMMAND, {"nodelist": r"\g<99>"}
        )
        self.assertEqual(self.requirements_of(out)["nodelist"], r"\g<99>")

    def test_existing_requirements_are_preserved(self):
        out = _update_command_requirements(self.COMMAND, {"ncpu": 2})
        self.assertEqual(self.requirements_of(out), {"mem": "8G", "ncpu": 2})

    def test_rest_of_the_command_is_untouched(self):
        out = _update_command_requirements(self.COMMAND, {"ncpu": 2})
        self.assertTrue(out.endswith("pype snippets --log /x foo"))


class TestResubmitDependencies(APICommandTestCase):
    """A resubmitted job may wait on parents that are still on their way.

    The scheduler only submits a pending job once each queue's readiness rule
    allows it, so a running parent is fine. Only a failed/cancelled parent is
    refused: the job could never run.
    """

    def set_status(self, **statuses):
        def change(d):
            for rid, status in statuses.items():
                d[rid]["status"] = status

        self.handler.runtime.apply(change)

    def add_job(self, rid, status, deps):
        self.handler.runtime.apply(
            lambda d: d.update({rid: {"status": status, "dependencies": deps}})
        )

    def test_running_parent_is_accepted(self):
        """Cancel a just-started job, bump its memory, resubmit it."""
        self.set_status(AAAAAAAAAA="running", BBBBBBBBBB="cancelled")
        result = self.call("resubmit_job", {"run_id": "BBBBBBBBBB"})
        self.assertTrue(result["success"], result)
        self.assertEqual(
            self.handler.runtime.read()["BBBBBBBBBB"]["status"], "pending"
        )
        self.assertEqual(result["reset"], ["BBBBBBBBBB"])

    def test_failed_parent_is_refused(self):
        self.set_status(AAAAAAAAAA="failed", BBBBBBBBBB="cancelled")
        result = self.call("resubmit_job", {"run_id": "BBBBBBBBBB"})
        self.assertFalse(result["success"])
        self.assertIn("resubmit it first", result["error"])

    def test_all_failed_resets_every_branch(self):
        # A cancelled child of the existing failed BBBBBBBBBB, plus an
        # independent failed root with its own cancelled child.
        self.add_job("CCCCCCCCCC", "cancelled", ["BBBBBBBBBB"])
        self.add_job("DDDDDDDDDD", "failed", [])
        self.add_job("EEEEEEEEEE", "cancelled", ["DDDDDDDDDD"])

        result = self.call("resubmit_job", {"all_failed": True})
        self.assertTrue(result["success"], result)
        self.assertEqual(
            set(result["resubmitted"]), {"BBBBBBBBBB", "DDDDDDDDDD"}
        )
        # Downstream jobs are reported too, so the UI can show them pending.
        self.assertEqual(
            set(result["reset"]),
            {"BBBBBBBBBB", "CCCCCCCCCC", "DDDDDDDDDD", "EEEEEEEEEE"},
        )
        data = self.handler.runtime.read()
        for rid in ("BBBBBBBBBB", "CCCCCCCCCC", "DDDDDDDDDD", "EEEEEEEEEE"):
            self.assertEqual(data[rid]["status"], "pending", rid)
        self.assertEqual(data["AAAAAAAAAA"]["status"], "completed")

        again = self.call("resubmit_job", {"all_failed": True})
        self.assertTrue(again["success"])
        self.assertEqual(again["reset"], [])
        self.assertEqual(again["message"], "Nothing to resubmit")


class TestAttemptTargeting(APICommandTestCase):
    """A command names the iteration of the job it was issued for.

    Without it, a resubmit issued against attempt 3 and arriving after the
    coordinator already started attempt 4 resubmits the job a second time. A
    job entry holds one queue_id, so the newer submission overwrites the older
    and the first job keeps running with nothing tracking it.
    """

    def setUp(self):
        super().setUp()
        self.handler.runtime.apply(
            lambda d: d["BBBBBBBBBB"].update(
                previous_attempts=[
                    {"attempt": 1, "status": "failed"},
                    {"attempt": 2, "status": "failed"},
                ]
            )
        )  # two finished runs, so the current attempt is 3

    def test_current_attempt_counts_from_one(self):
        self.assertEqual(
            self.handler.current_attempt(
                self.handler.runtime.read()["BBBBBBBBBB"]
            ),
            3,
        )
        self.assertEqual(self.handler.current_attempt({}), 1)

    def test_stale_attempt_is_refused(self):
        for command_type, extra in (
            ("edit_job_resources", {"resources": {"mem": "64G"}}),
            ("resubmit_job", {}),
        ):
            result = self.call(
                command_type, {"run_id": "BBBBBBBBBB", "attempt": 2, **extra}
            )
            self.assertFalse(result["success"], command_type)
            self.assertIn("attempt 2", result["error"])
            self.assertIn("attempt 3", result["error"])

    def test_current_attempt_is_accepted(self):
        result = self.call(
            "edit_job_resources",
            {"run_id": "BBBBBBBBBB", "attempt": 3, "resources": {"mem": "64G"}},
        )
        self.assertTrue(result["success"])

    def test_attempt_beyond_the_current_one_is_refused(self):
        result = self.call(
            "edit_job_resources",
            {"run_id": "BBBBBBBBBB", "attempt": 9, "resources": {"mem": "64G"}},
        )
        self.assertFalse(result["success"])

    def test_omitting_the_attempt_keeps_the_old_behaviour(self):
        """An older UI that does not send it must keep working."""
        result = self.call(
            "edit_job_resources",
            {"run_id": "BBBBBBBBBB", "resources": {"mem": "64G"}},
        )
        self.assertTrue(result["success"])

    def test_non_integer_attempt_is_refused(self):
        for bad in ("3", 3.0, True, [3]):
            result = self.call(
                "edit_job_resources",
                {
                    "run_id": "BBBBBBBBBB",
                    "attempt": bad,
                    "resources": {"mem": "1G"},
                },
            )
            self.assertFalse(result["success"], repr(bad))

    def test_cancel_checks_the_attempt_too(self):
        result = self.call(
            "cancel", {"queue_id": "2", "run_id": "BBBBBBBBBB", "attempt": 2}
        )
        self.assertFalse(result["success"])
        self.assertIn("attempt", result["error"])

    def test_cancel_resolves_the_job_without_a_run_id(self):
        result = self.call("cancel", {"queue_id": "2", "attempt": 2})
        self.assertFalse(result["success"])
        self.assertIn("attempt", result["error"])

    def test_a_resubmit_advances_the_attempt(self):
        """So the same command replayed afterwards no longer applies."""
        self.assertTrue(
            self.call("resubmit_job", {"run_id": "BBBBBBBBBB", "attempt": 3})[
                "success"
            ]
        )
        again = self.call(
            "resubmit_job", {"run_id": "BBBBBBBBBB", "attempt": 3}
        )
        self.assertFalse(again["success"])


class TestCommandReplay(unittest.TestCase):
    """A command must run at most once per coordinator, however the ack goes.

    The server stops serving a command once it is acknowledged, and
    acknowledge_command returns None on any network error without the caller
    checking. So a lost ack means the same command arrives again on the next
    poll, by which time the state has moved on: a replayed cancel kills jobs
    started since, a replayed resubmit queues a second extra run.
    """

    def setUp(self):
        self.executed = []
        self.acked = []
        self.completed = []

        watcher = CommandWatcher.__new__(CommandWatcher)
        watcher.queuelog = type(
            "L", (), {"log": logging.getLogger("test_replay")}
        )()
        watcher._handled = {}
        watcher.progress_watcher = None
        watcher.runtime_file = None
        watcher.queue_handler = object()

        client = mock.Mock()
        client.acknowledge_command.side_effect = lambda cid: self.acked.append(
            cid
        )
        client.complete_command.side_effect = (
            lambda cid, **kw: self.completed.append((cid, kw.get("success")))
        )
        watcher.api_client = client
        self.watcher = watcher

    def deliver(self, commands):
        """Drive one poll batch through the real replay logic."""
        for cmd in commands:
            cmd_id = cmd.get("id")
            key = self.watcher._replay_key(cmd)
            if key is not None and key in self.watcher._handled:
                self.watcher._report(cmd_id, self.watcher._handled[key])
                continue
            result = {"success": True, "echo": cmd.get("message")}
            self.executed.append((cmd_id, cmd.get("message")))
            if key is not None:
                self.watcher._remember(key, result)
            self.watcher._report(cmd_id, result)

    def test_replayed_state_change_is_not_executed_again(self):
        cmd = {"id": 7, "command_type": "cancel", "message": "{}"}
        self.deliver([cmd])
        self.deliver([cmd])  # server re-served it: the ack was lost
        self.assertEqual(len(self.executed), 1, "the command ran exactly once")

    def test_replayed_command_is_re_reported(self):
        """Re-acking matters: it is how the server learns to stop re-sending."""
        cmd = {"id": 7, "command_type": "cancel", "message": "{}"}
        self.deliver([cmd])
        self.deliver([cmd])
        self.assertEqual(self.acked, [7, 7])
        self.assertEqual(self.completed, [(7, True), (7, True)])

    def test_same_id_with_a_new_payload_is_a_new_request(self):
        """compute.bio keeps one WorkerCommand row per (pipeline, command_type)
        and rewrites its message, so a second resubmit for a different job
        arrives carrying the previous request's id."""
        self.deliver(
            [
                {
                    "id": 9,
                    "command_type": "resubmit_job",
                    "message": '{"run_id": "AAAAAAAAAA"}',
                }
            ]
        )
        self.deliver(
            [
                {
                    "id": 9,
                    "command_type": "resubmit_job",
                    "message": '{"run_id": "BBBBBBBBBB"}',
                }
            ]
        )
        self.assertEqual(
            len(self.executed), 2, "the second job must be resubmitted"
        )

    def test_reads_are_never_deduplicated(self):
        """The reported regression: asking for stdout after stderr reused the
        same command id, so the log request was answered from cache."""
        stderr = {
            "id": 3,
            "command_type": "get_snippet_logs",
            "message": '{"task_id": "X", "log_type": "stderr"}',
        }
        stdout = {
            "id": 3,
            "command_type": "get_snippet_logs",
            "message": '{"task_id": "X", "log_type": "stdout"}',
        }
        self.deliver([stderr])
        self.deliver([stdout])
        self.deliver([stderr])  # a refresh must refetch, not echo
        self.assertEqual(len(self.executed), 3)
        self.assertIsNone(self.watcher._replay_key(stdout))

    def test_distinct_commands_all_run(self):
        self.deliver(
            [
                {"id": i, "command_type": "cancel", "message": "{}"}
                for i in range(3)
            ]
        )
        self.assertEqual(len(self.executed), 3)

    def test_history_is_capped(self):
        for i in range(compute_bio_api._HANDLED_HISTORY + 50):
            self.watcher._remember((i, "cancel", "{}"), {"success": True})
        self.assertLessEqual(
            len(self.watcher._handled), compute_bio_api._HANDLED_HISTORY
        )
        self.assertIn(
            (compute_bio_api._HANDLED_HISTORY + 49, "cancel", "{}"),
            self.watcher._handled,
            "the most recent commands must be the ones retained",
        )


class TestPlaintextWarning(unittest.TestCase):
    """http puts the API token on the wire in clear."""

    def client(self, url):
        log = mock.Mock()
        client = ComputeBioAPIClient.__new__(ComputeBioAPIClient)
        client.api_url = url
        client.token = "secret"
        client.timeout = 1
        client.queuelog = type("L", (), {"log": log})()
        return client, log

    def test_bare_host_defaults_to_tls(self):
        log = type("L", (), {"log": mock.Mock()})()
        client = ComputeBioAPIClient("example.org/api", "tok", log)
        self.assertTrue(client.api_url.startswith("https://"))

    def test_http_warns_on_every_request(self):
        client, log = self.client("http://127.0.0.1:8000/api")
        # urlopen is stubbed so the test never leaves the machine; the warning
        # is emitted before the request is attempted either way.
        with mock.patch.object(
            compute_bio_api, "urlopen", side_effect=OSError("no")
        ):
            for _ in range(3):
                client._make_request("GET", "health/")
        insecure = [
            c for c in log.warning.call_args_list if "INSECURE" in str(c)
        ]
        self.assertEqual(
            len(insecure), 3, "one warning per request, not once at startup"
        )

    def test_https_does_not_warn(self):
        client, log = self.client("https://example.org/api")
        with mock.patch.object(
            compute_bio_api, "urlopen", side_effect=OSError("no")
        ):
            client._make_request("GET", "health/")
        self.assertFalse(
            [c for c in log.warning.call_args_list if "INSECURE" in str(c)]
        )


if __name__ == "__main__":
    unittest.main()
