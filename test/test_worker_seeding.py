"""An instance that could not be seeded must not be declared ready.

Observed twice in one evening, from the same flakiness with two different
outcomes decided only by which ssh call happened to be reset:

    PYPE_HOME rsync to 51.158.114.48 failed        <- warned, ignored
    PYPE_MODULES rsync to 51.158.114.48 failed     <- warned, ignored
    Instance e19d33bd (51.158.114.48) seeded       <- declared success

The job then started on a worker holding neither the workflow nor the snapshot
registry and sat in `running` for the life of the pipeline. The other run's
`touch` of the ready marker was the call that got reset, which does raise, so
that one failed cleanly and could be retried.

Seeding either works or provisioning fails. There is no third outcome.
"""

import types
import unittest
from unittest import mock

from pype.exceptions import PypeError
from pype.pype_modules.queues.scaleway import (
    _RSYNC_ATTEMPTS,
    _rsync_retrying,
    ScalewayQueue,
)


def queue(**over):
    q = ScalewayQueue.__new__(ScalewayQueue)
    q.log = types.SimpleNamespace(log=mock.Mock())
    q._ssh_key_path = "/tmp/key"
    for k, v in over.items():
        setattr(q, k, v)
    return q


class TestRetrying(unittest.TestCase):
    """A reset seconds after _wait_ssh succeeded is routine, not a verdict."""

    def test_a_transient_reset_is_retried_and_succeeds(self):
        log = types.SimpleNamespace(log=mock.Mock())
        attempts = [RuntimeError("kex_exchange_identification: reset"), None]

        def run(*a, **k):
            outcome = attempts.pop(0)
            if outcome:
                raise outcome

        with mock.patch(
            "pype.pype_modules.queues.scaleway.subprocess.run", side_effect=run
        ), mock.patch("pype.pype_modules.queues.scaleway.time.sleep"):
            self.assertTrue(_rsync_retrying(["rsync"], "PYPE_HOME", log))

    def test_it_gives_up_after_the_configured_attempts(self):
        log = types.SimpleNamespace(log=mock.Mock())
        with mock.patch(
            "pype.pype_modules.queues.scaleway.subprocess.run",
            side_effect=RuntimeError("reset"),
        ) as run, mock.patch(
            "pype.pype_modules.queues.scaleway.time.sleep"
        ):
            self.assertFalse(_rsync_retrying(["rsync"], "PYPE_HOME", log))
        self.assertEqual(run.call_count, _RSYNC_ATTEMPTS)

    def test_giving_up_is_reported(self):
        log = types.SimpleNamespace(log=mock.Mock())
        with mock.patch(
            "pype.pype_modules.queues.scaleway.subprocess.run",
            side_effect=RuntimeError("reset"),
        ), mock.patch("pype.pype_modules.queues.scaleway.time.sleep"):
            _rsync_retrying(["rsync"], "PYPE_MODULES", log)
        said = " ".join(str(c) for c in log.log.warning.call_args_list)
        self.assertIn("PYPE_MODULES", said)


class TestSeedingIsAllOrNothing(unittest.TestCase):
    def test_a_failed_pype_home_seed_aborts_provisioning(self):
        """Without it the worker has no snapshot registry and no profile."""
        q = queue(_rsync_to_instance=mock.Mock(return_value=False))
        with mock.patch("os.path.isdir", return_value=True):
            with self.assertRaises(PypeError) as caught:
                q._seed_worker_home("1.2.3.4")
        self.assertIn("PYPE_HOME", str(caught.exception))

    def test_a_failed_modules_sync_aborts_before_the_ready_marker(self):
        """The marker is the signal that a job may start; it must not lie."""
        q = queue(_rsync_to_instance=mock.Mock(return_value=False))
        with mock.patch("os.path.isdir", return_value=True), mock.patch.dict(
            "os.environ", {"PYPE_MODULES": "/modules"}
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_run"
        ) as ssh_run:
            with self.assertRaises(PypeError) as caught:
                q._sync_pype_modules("1.2.3.4")
        self.assertIn("PYPE_MODULES", str(caught.exception))
        ssh_run.assert_not_called()

    def test_a_successful_sync_reaches_the_ready_marker(self):
        q = queue(_rsync_to_instance=mock.Mock(return_value=True))
        with mock.patch("os.path.isdir", return_value=True), mock.patch.dict(
            "os.environ", {"PYPE_MODULES": "/modules"}
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._ssh_run"
        ) as ssh_run:
            ssh_run.return_value = types.SimpleNamespace(
                returncode=0, stderr=""
            )
            q._sync_pype_modules("1.2.3.4")
        ssh_run.assert_called_once()

    def test_provisioning_records_the_failure_for_the_loop(self):
        """The loop reads provision_error and fails the job, which retries it."""
        info = {"server_id": "srv-1", "abandoned": False}
        q = queue(
            _compute_api=mock.Mock(),
            _wait_ssh=mock.Mock(return_value=True),
            _wait_cloud_init=mock.Mock(return_value=True),
            _carbon_cache_mtime=mock.Mock(return_value=0.0),
            _seed_worker_home=mock.Mock(
                side_effect=PypeError("Could not sync PYPE_MODULES to 1.2.3.4")
            ),
        )
        q._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        q._provision_instance("RUN1", info)
        self.assertIn("PYPE_MODULES", info["provision_error"])
        self.assertFalse(info.get("seeded"))



class TestWaitingForCloudInit(unittest.TestCase):
    """Answering ssh once is not the same as being ready.

    cloud-init restarts sshd partway through its run, so a seed landing in
    that restart is reset mid-handshake. Waiting for cloud-init's own
    completion marker removes the race instead of retrying through it.
    """

    def test_provisioning_stops_if_cloud_init_never_finishes(self):
        info = {"server_id": "srv-1", "abandoned": False}
        q = queue(
            _compute_api=mock.Mock(),
            _wait_ssh=mock.Mock(return_value=True),
            _wait_cloud_init=mock.Mock(return_value=False),
            _seed_worker_home=mock.Mock(),
        )
        q._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        q._provision_instance("RUN1", info)
        self.assertIn("cloud-init", info["provision_error"])
        q._seed_worker_home.assert_not_called()

    def test_it_waits_before_seeding_not_after(self):
        """Seeding first is the bug; the order is the entire fix."""
        info = {"server_id": "srv-1", "abandoned": False}
        order = []
        q = queue(
            _compute_api=mock.Mock(),
            _wait_ssh=mock.Mock(return_value=True),
            _carbon_cache_mtime=mock.Mock(return_value=0.0),
        )
        q._wait_cloud_init = lambda ip: (order.append("cloud-init"), True)[1]
        q._seed_worker_home = lambda ip: order.append("seed")
        q._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        q._provision_instance("RUN1", info)
        self.assertEqual(order, ["cloud-init", "seed"])
        self.assertTrue(info["seeded"])


if __name__ == "__main__":
    unittest.main()
