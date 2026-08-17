"""Neither the API nor SSH is reliable, and neither may fail a healthy job.

Two seams carry every remote interaction this queue has. `_ScalewayAPI._call`
had no timeout and no retry, so a hung request blocked whichever thread made it
(on the loop thread, the whole coordinator, since `_wait_state`'s deadline is
checked between calls and the block is inside its `read()`), and a rate limiter
failed a job that was fine.

SSH reports its own failures as exit status 255 rather than by raising, so a
reset connection and a remote command that exited nonzero looked identical. The
status poll recorded a 255 as a successful connection, which exempted an
unreachable instance from the unresponsiveness timeout that exists to catch it.
"""

import io
import subprocess
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from pype.pype_modules.queues.scaleway import (
    _API_ATTEMPTS,
    _API_TIMEOUT_S,
    _RSYNC_ATTEMPTS,
    _SSH_TRANSPORT_RC,
    _UNRESPONSIVE_TIMEOUT_S,
    _ScalewayAPI,
    _ssh_argv,
    _ssh_control_opts,
    _ssh_control_socket,
    _ssh_retrying,
    _ssh_transport_failed,
    ScalewayQueue,
)
from pype.utils.runtime import JobStatus


def _log():
    return types.SimpleNamespace(log=mock.Mock())


def http_error(code, body=b'{"type": "internal_server_error"}'):
    return urllib.error.HTTPError(
        "https://api.scaleway.com/x", code, "err", {}, io.BytesIO(body)
    )


def ok(payload=b'{"id": "vol-1"}', status=200):
    response = mock.MagicMock()
    response.status = status
    response.read.return_value = payload
    response.__enter__.return_value = response
    return response


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.api = _ScalewayAPI("secret", "fr-par-1", "proj")
        patcher = mock.patch(
            "pype.pype_modules.queues.scaleway.time.sleep"
        )
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, responses, method="GET"):
        """Serve *responses* in order; each is a response or an exception."""
        with mock.patch(
            "pype.pype_modules.queues.scaleway.urllib.request.urlopen",
            side_effect=responses,
        ) as urlopen:
            try:
                result = self.api._call(
                    "https://api.scaleway.com/x", method, api="Block API"
                )
                error = None
            except Exception as e:
                result, error = None, e
        return urlopen, result, error


class TestEveryRequestIsBounded(ApiTestCase):
    def test_a_request_cannot_hang_forever(self):
        """urlopen with no timeout inherits the global default of None."""
        urlopen, _, _ = self.call([ok()])
        self.assertEqual(urlopen.call_args.kwargs["timeout"], _API_TIMEOUT_S)

    def test_a_204_is_still_an_empty_answer(self):
        _, result, error = self.call([ok(b"", status=204)])
        self.assertEqual(result, {})
        self.assertIsNone(error)

    def test_an_empty_body_is_not_a_parse_error(self):
        _, result, _ = self.call([ok(b"")])
        self.assertEqual(result, {})


class TestRetryingWhatSaysNothingAboutTheRequest(ApiTestCase):
    def test_a_rate_limited_read_is_repeated(self):
        urlopen, result, error = self.call([http_error(429), ok()])
        self.assertIsNone(error)
        self.assertEqual(result, {"id": "vol-1"})
        self.assertEqual(urlopen.call_count, 2)

    def test_a_transient_5xx_read_is_repeated(self):
        for code in (500, 502, 503, 504):
            _, result, error = self.call([http_error(code), ok()])
            self.assertIsNone(error, f"HTTP {code}")

    def test_a_dropped_connection_is_repeated(self):
        _, result, error = self.call(
            [urllib.error.URLError("Connection reset by peer"), ok()]
        )
        self.assertIsNone(error)

    def test_a_timeout_is_repeated(self):
        _, _, error = self.call([TimeoutError("timed out"), ok()])
        self.assertIsNone(error)

    def test_it_gives_up_rather_than_retrying_forever(self):
        urlopen, _, error = self.call([http_error(503)] * (_API_ATTEMPTS + 2))
        self.assertEqual(urlopen.call_count, _API_ATTEMPTS)
        self.assertIsNotNone(error)

    def test_a_retry_is_never_silent(self):
        """A silent retry hides a degrading zone until the run is over."""
        with mock.patch(
            "pype.pype_modules.queues.scaleway._LOG"
        ) as module_log:
            self.call([http_error(503), ok()])
        self.assertTrue(module_log.warning.called)

    def test_it_backs_off_between_attempts(self):
        self.call([http_error(503), http_error(503), ok()])
        delays = [c.args[0] for c in self.sleep.call_args_list]
        self.assertEqual(delays, sorted(delays))
        self.assertGreater(delays[-1], delays[0])


class TestNotRetryingWhatCouldHaveWorked(ApiTestCase):
    """A POST creates something and Scaleway takes no idempotency key, so a
    repeat can leave a second volume nobody tracks and nothing but the invoice
    to say so."""

    def test_a_5xx_on_a_post_is_not_repeated(self):
        """It is reachable after the resource was created."""
        urlopen, _, error = self.call([http_error(500), ok()], method="POST")
        self.assertEqual(urlopen.call_count, 1)
        self.assertIsNotNone(error)

    def test_a_dropped_connection_on_a_post_is_not_repeated(self):
        """No response arrived, so it may or may not have created the volume."""
        urlopen, _, _ = self.call(
            [urllib.error.URLError("reset"), ok()], method="POST"
        )
        self.assertEqual(urlopen.call_count, 1)

    def test_a_rate_limiter_refusal_on_a_post_is_repeated(self):
        """429 is the request being refused before it reached a handler."""
        urlopen, _, error = self.call([http_error(429), ok()], method="POST")
        self.assertEqual(urlopen.call_count, 2)
        self.assertIsNone(error)

    def test_a_service_unavailable_on_a_post_is_repeated(self):
        urlopen, _, error = self.call([http_error(503), ok()], method="POST")
        self.assertEqual(urlopen.call_count, 2)
        self.assertIsNone(error)

    def test_a_refusal_is_never_repeated(self):
        """A quota or a precondition is about this request and will not change."""
        for code in (400, 403, 404, 409, 412):
            urlopen, _, error = self.call([http_error(code), ok()])
            self.assertEqual(urlopen.call_count, 1, f"HTTP {code}")
            self.assertIsNotNone(error)


class TestTheReasonStillReachesTheCaller(ApiTestCase):
    """`create_volume_from_snapshot` retries on precondition_failed and
    `_submit_job` bounces a job on a quota error, both by matching the body."""

    def test_the_body_is_in_the_message(self):
        _, _, error = self.call(
            [http_error(412, b'{"type": "precondition_failed"}')]
        )
        self.assertIn("precondition_failed", str(error))

    def test_the_body_survives_the_last_retry(self):
        # A fresh error per attempt: the body is a stream, and reading it twice
        # is exactly the bug `_call` avoids by reading it once into `detail`.
        _, _, error = self.call(
            [
                http_error(429, b'{"type": "quotas_exceeded"}')
                for _ in range(_API_ATTEMPTS)
            ]
        )
        self.assertIn("quotas_exceeded", str(error))

    def test_the_status_and_the_api_name_are_named_too(self):
        _, _, error = self.call([http_error(403, b"nope")])
        self.assertIn("403", str(error))
        self.assertIn("Block API", str(error))

    def test_a_network_error_names_its_kind(self):
        _, _, error = self.call([urllib.error.URLError("no route to host")] * 4)
        self.assertIn("URLError", str(error))
        self.assertIn("no route to host", str(error))


class TestMultiplexing(unittest.TestCase):
    """Without it every status poll of every instance is a fresh handshake, and
    that load against a just-booted sshd is what resets connections."""

    def test_the_socket_lives_beside_the_run_key(self):
        """The queue creates that directory 0700 and removes it at cleanup, so
        nothing new owns the lifetime and no other user can pre-create it."""
        opts = _ssh_control_opts("/tmp/scw-ssh-abc/id_rsa")
        joined = " ".join(opts)
        self.assertIn("ControlMaster=auto", joined)
        self.assertIn("ControlPath=/tmp/scw-ssh-abc/cm-%h", joined)
        self.assertIn("ControlPersist=", joined)

    def test_the_socket_path_is_computable_by_this_module(self):
        """A socket a killed ssh left behind has to be removable, and `%C` is a
        hash only ssh can compute."""
        self.assertEqual(
            _ssh_control_socket("/tmp/scw-ssh-abc/id_rsa", "1.2.3.4"),
            Path("/tmp/scw-ssh-abc/cm-1.2.3.4"),
        )
        self.assertIsNone(_ssh_control_socket(None, "1.2.3.4"))

    def test_ssh_is_not_asked_to_retry_underneath_its_own_timeout(self):
        """ConnectionAttempts=3 with ConnectTimeout=5 outlasts wait_ssh's 10 s
        subprocess timeout, so the probe was killed rather than answering, and a
        killed ssh leaves a socket that disables multiplexing silently."""
        self.assertNotIn("ConnectionAttempts", " ".join(_ssh_argv("/tmp/k/id")))

    def test_a_keyless_call_is_not_multiplexed(self):
        """`spawn` hands an instance to a person; there is no run directory."""
        self.assertEqual(_ssh_control_opts(None), ())
        self.assertNotIn("ControlMaster=auto", " ".join(_ssh_argv(None)))

    def test_the_standard_options_are_still_there(self):
        joined = " ".join(_ssh_argv("/tmp/k/id_rsa"))
        self.assertIn("StrictHostKeyChecking=no", joined)
        self.assertIn("UserKnownHostsFile=/dev/null", joined)
        self.assertIn("ServerAliveInterval=15", joined)


class TestTellingSshApartFromWhatItCarried(unittest.TestCase):
    def result(self, returncode, stderr=""):
        return subprocess.CompletedProcess([], returncode, "", stderr)

    def test_255_is_a_transport_failure(self):
        self.assertTrue(_ssh_transport_failed(self.result(255)))
        self.assertEqual(_SSH_TRANSPORT_RC, 255)

    def test_a_command_that_failed_is_an_answer(self):
        self.assertFalse(_ssh_transport_failed(self.result(1)))
        self.assertFalse(_ssh_transport_failed(self.result(0)))

    def test_nothing_at_all_is_not_a_transport_failure_by_itself(self):
        """None means the caller already handled it."""
        self.assertFalse(_ssh_transport_failed(None))


class TestSshRetrying(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("pype.pype_modules.queues.scaleway.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, results):
        log = _log()
        with mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_run", side_effect=results
        ) as ssh_run, mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_drop_master"
        ) as drop:
            result = _ssh_retrying("1.2.3.4", "true", "/tmp/k", "Poll", log)
        return result, ssh_run, drop, log

    def completed(self, returncode, stdout=""):
        return subprocess.CompletedProcess([], returncode, stdout, "")

    def test_a_reset_connection_is_repeated(self):
        result, ssh_run, _, _ = self.run_with(
            [self.completed(255), self.completed(0, "hello")]
        )
        self.assertEqual(result.stdout, "hello")
        self.assertEqual(ssh_run.call_count, 2)

    def test_a_remote_command_failure_is_returned_not_repeated(self):
        """A missing file is an answer; asking again gives the same one."""
        result, ssh_run, _, _ = self.run_with([self.completed(1)])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(ssh_run.call_count, 1)

    def test_a_timeout_is_repeated(self):
        result, ssh_run, _, _ = self.run_with(
            [subprocess.TimeoutExpired("ssh", 30), self.completed(0)]
        )
        self.assertEqual(ssh_run.call_count, 2)
        self.assertIsNotNone(result)

    def test_it_gives_up_and_says_so(self):
        result, ssh_run, _, log = self.run_with(
            [self.completed(255)] * (_RSYNC_ATTEMPTS + 2)
        )
        self.assertIsNone(result)
        self.assertEqual(ssh_run.call_count, _RSYNC_ATTEMPTS)
        self.assertTrue(log.log.warning.called)

    def test_a_wedged_multiplexed_connection_is_dropped_before_retrying(self):
        """Otherwise one wedged master answers 255 for every later call and a
        healthy instance is failed for being unresponsive."""
        _, _, drop, _ = self.run_with(
            [self.completed(255), self.completed(0)]
        )
        drop.assert_called_once_with("1.2.3.4", "/tmp/k")

    def test_no_log_is_not_a_crash(self):
        """The API command handler's log is optional."""
        with mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_run",
            side_effect=[self.completed(255)] * _RSYNC_ATTEMPTS,
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_drop_master"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._LOG"
        ) as module_log:
            self.assertIsNone(
                _ssh_retrying("1.2.3.4", "true", "/tmp/k", "Poll", None)
            )
        self.assertTrue(module_log.warning.called)


class TestTheStatusPoll(unittest.TestCase):
    """A poll that could not connect says nothing about the job."""

    def queue(self, state="running", **info_over):
        queue = ScalewayQueue.__new__(ScalewayQueue)
        queue.log = _log()
        queue._ssh_key_path = "/tmp/scw-ssh-x/id_rsa"
        queue._compute_api = mock.Mock()
        queue._compute_api.get_server.return_value = {"state": state}
        queue._refresh_carbon_cache = mock.Mock()
        self.now = time.time()
        info = {
            "server_id": "srv-1",
            "ip": "1.2.3.4",
            "seeded": True,
            "seeded_at": self.now,
            "submitted_at": self.now,
            "last_ssh_ok_at": self.now,
            "job_started_at": self.now,
        }
        info.update(info_over)
        queue._instance_info = {"run-1": info}
        return queue, info

    def poll_output(self, exit_code=""):
        """What the remote poll script prints, in its own separators."""
        return (
            f"started\n{ScalewayQueue._POLL_STARTED_SEPARATOR}\n"
            f"{exit_code}\n{ScalewayQueue._POLL_SEPARATOR}\n"
        )

    def poll(self, queue, ssh_result):
        with mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_run",
            return_value=ssh_result,
        ) if ssh_result is not None else mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_run",
            side_effect=subprocess.TimeoutExpired("ssh", 15),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_drop_master"
        ) as drop:
            status = queue._check_job_status("run-1", {})
        return status, drop

    def completed(self, returncode, stdout="", stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    def test_an_exit_code_is_the_job_s_verdict(self):
        queue, _ = self.queue()
        (status, _), _ = self.poll(
            queue, self.completed(0, self.poll_output("0"))
        )
        self.assertEqual(status, JobStatus.COMPLETED)

    def test_a_transport_failure_does_not_count_as_a_connection(self):
        """Recording it is what exempted an unreachable instance from the
        timeout meant to catch it: a 255 every cycle looked like contact."""
        queue, info = self.queue()
        self.poll(queue, self.completed(255, "", "kex_exchange: reset"))
        self.assertEqual(info["last_ssh_ok_at"], self.now)

    def test_a_transport_failure_drops_the_multiplexed_connection(self):
        queue, _ = self.queue()
        _, drop = self.poll(queue, self.completed(255))
        drop.assert_called_once_with("1.2.3.4", "/tmp/scw-ssh-x/id_rsa")

    def test_a_transport_failure_is_reported(self):
        queue, _ = self.queue()
        self.poll(queue, self.completed(255, "", "connection reset"))
        said = " ".join(
            str(c) for c in queue.log.log.warning.call_args_list
        )
        self.assertIn("connection reset", said)

    def test_a_running_instance_that_missed_one_poll_is_still_running(self):
        queue, _ = self.queue(state="running")
        (status, _), _ = self.poll(queue, self.completed(255))
        self.assertEqual(status, JobStatus.RUNNING)

    def test_a_successful_poll_asks_scaleway_nothing(self):
        """One SSH round trip per instance per cycle is the whole budget."""
        queue, _ = self.queue()
        self.poll(queue, self.completed(0, self.poll_output()))
        queue._compute_api.get_server.assert_not_called()

    def test_a_stopped_instance_fails_the_job(self):
        queue, _ = self.queue(state="stopped")
        (status, reason), _ = self.poll(queue, self.completed(255))
        self.assertEqual(status, JobStatus.FAILED)
        self.assertIn("stopped", reason)

    def test_an_errored_instance_fails_the_job(self):
        queue, _ = self.queue(state="error")
        (status, _), _ = self.poll(queue, self.completed(255))
        self.assertEqual(status, JobStatus.FAILED)

    def test_lasting_silence_fails_the_job_whatever_the_instance_says(self):
        """The exit code is only readable over SSH, so a lasting silence means
        the outcome is unobtainable and a resume has to re-run the step."""
        queue, _ = self.queue(state="running")
        with mock.patch(
            "pype.pype_modules.queues.scaleway.time.time",
            return_value=self.now + _UNRESPONSIVE_TIMEOUT_S + 60,
        ):
            (status, reason), _ = self.poll(queue, self.completed(255))
        self.assertEqual(status, JobStatus.FAILED)
        self.assertIn("unresponsive", reason)

    def test_the_message_names_which_of_the_two_it_was(self):
        """Silence from a running instance is an sshd or network fault, and
        that is what a person needs to read."""
        for state, expected in (
            ("running", "sshd"),
            ("unknown", "state unknown"),
        ):
            queue, _ = self.queue(state=state)
            with mock.patch(
                "pype.pype_modules.queues.scaleway.time.time",
                return_value=self.now + _UNRESPONSIVE_TIMEOUT_S + 60,
            ):
                (_, reason), _ = self.poll(queue, self.completed(255))
            self.assertIn(expected, reason)

    def test_an_instance_never_reached_is_left_to_the_provisioning_timeout(self):
        """It names that cause instead, and the seeding step sets last_ssh_ok_at
        so the one instance never reachable is not the one exempt from checks."""
        queue, _ = self.queue(state="running", last_ssh_ok_at=None)
        with mock.patch(
            "pype.pype_modules.queues.scaleway.time.time",
            return_value=self.now + _UNRESPONSIVE_TIMEOUT_S + 60,
        ):
            (status, _), _ = self.poll(queue, self.completed(255))
        self.assertEqual(status, JobStatus.RUNNING)


if __name__ == "__main__":
    unittest.main()
