"""PYPE_MAX_JOBS_IN_QUEUE is a number, and every use of it is arithmetic.

It was declared `"type": str` in __config__, so setting the env var handed a
string to all three job-based queues. It reached `self.max_jobs - current`
inside the progress display and raised TypeError there, after the pipeline had
already printed itself complete. parallel escaped only because it uses a local
resource manager instead.
"""

import unittest
from unittest import mock

from pype.utils.queues import JobCountQuotaManager


class Counting(JobCountQuotaManager):
    counted_locally = True


class TestMaxJobsIsANumber(unittest.TestCase):
    def test_a_string_cap_is_coerced(self):
        """A resumed run reads queue_config.max_jobs back out of its YAML."""
        mgr = Counting("8")
        self.assertEqual(mgr.max_jobs, 8)
        self.assertEqual(mgr.get_stats()["available_slots"], 8)

    def test_the_arithmetic_that_used_to_raise(self):
        mgr = Counting("2")
        mgr.allocate()
        self.assertEqual(mgr.get_stats()["available_slots"], 1)
        self.assertTrue(mgr.can_allocate())
        mgr.allocate()
        self.assertFalse(mgr.can_allocate())

    def test_an_int_is_unaffected(self):
        self.assertEqual(Counting(10).max_jobs, 10)

    def test_the_config_declares_it_as_an_int(self):
        with mock.patch.dict("os.environ", {"PYPE_MAX_JOBS_IN_QUEUE": "8"}):
            import importlib

            import pype.__config__ as cfg

            importlib.reload(cfg)
            self.assertEqual(cfg.PYPE_MAX_JOBS_IN_QUEUE, 8)
        importlib.reload(cfg)


class TestAnUnfinishedRunIsNotASuccess(unittest.TestCase):
    """"Nothing failed" is not "everything finished"."""

    def summary(self, **kw):
        from pype.utils.progress import ProgressDisplay

        display = ProgressDisplay.__new__(ProgressDisplay)
        display.console = mock.Mock()
        return ProgressDisplay.show_summary(display, **kw)

    def test_pending_jobs_are_not_reported_as_success(self):
        text = self.summary(total_jobs=20, completed=0, failed=0)
        self.assertNotIn("All jobs completed successfully", text)
        self.assertIn("did not finish", text)

    def test_a_real_success_still_says_so(self):
        text = self.summary(total_jobs=20, completed=20, failed=0)
        self.assertIn("All jobs completed successfully", text)

    def test_failures_are_unchanged(self):
        text = self.summary(total_jobs=20, completed=19, failed=1)
        self.assertNotIn("All jobs completed successfully", text)



class TestABadSettingNamesItself(unittest.TestCase):
    """A conversion failure happens at import, before any logger exists.

    It used to surface as a bare `ValueError: invalid literal for int()` with
    nothing saying which variable was wrong, which is the same shape of
    problem as the TypeError this file exists for: a traceback that never
    mentions __config__ for a fault that is entirely in __config__.
    """

    def reload(self, env):
        import importlib

        import pype.__config__ as cfg

        with mock.patch.dict("os.environ", env):
            try:
                importlib.reload(cfg)
            finally:
                pass
        return cfg

    def tearDown(self):
        import importlib

        import pype.__config__ as cfg

        importlib.reload(cfg)

    def test_the_variable_the_value_and_the_type_are_all_named(self):
        from pype.exceptions import PypeError

        with self.assertRaises(PypeError) as caught:
            self.reload({"PYPE_MAX_JOBS_IN_QUEUE": "abc"})
        message = str(caught.exception)
        self.assertIn("PYPE_MAX_JOBS_IN_QUEUE", message)
        self.assertIn("abc", message)
        self.assertIn("int", message)
        self.assertIn("environment", message)

    def test_a_bad_value_is_fatal_rather_than_ignored(self):
        """Falling back to the default would ignore what the user set."""
        from pype.exceptions import PypeError

        with self.assertRaises(PypeError):
            self.reload({"PYPE_QUEUE_POLL_INTERVAL": "soon"})

    def test_counts_are_numbers_now(self):
        cfg = self.reload({"PYPE_NCPU": "4", "PYPE_GPU": "2"})
        self.assertEqual(cfg.PYPE_NCPU, 4)
        self.assertEqual(cfg.PYPE_GPU, 2)

    def test_a_setting_that_carries_a_unit_stays_a_string(self):
        cfg = self.reload({"PYPE_MEM": "4gb"})
        self.assertEqual(cfg.PYPE_MEM, "4gb")


if __name__ == "__main__":
    unittest.main()
