"""Carbon intensity cache: quality labelling, upgrades, and fetch pacing.

The failure this pins is a real one. The cache used to be a SQLite database
created with ``CREATE TABLE IF NOT EXISTS`` and no schema version, written with
``INSERT OR IGNORE``, and initialised inside ``except Exception: pass``. A
change to the module left an old table in place, every read and write raised,
every failure was swallowed, and every run silently reported the flat 300
gCO2eq/kWh default for a month. Deleting the file by hand was the only cure.

So these tests cover, in order of how badly they bit: that a weak first answer
can be replaced within the same hour, that an unusable cache is loud rather
than silent, that a failed fetch is retried at the next checkpoint instead of
being locked in for the hour, and that a value carried over from an earlier
hour is labelled rather than passed off as current.
"""

import datetime as dt
import json
import logging
import os
import tempfile
import unittest
from unittest import mock

from carbon_intensity import IntensityRecord

from pype.utils.carbon import (
    CarbonCache,
    IntensityValue,
    estimate_job_co2_from_samples,
    measured_fraction,
    quality_rank,
)


def record(value, kind, hour=None, source="test", accounting="production"):
    """An IntensityRecord as a provider would return it."""
    hour = hour or dt.datetime.now(dt.timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )
    return IntensityRecord(
        zone="FR",
        start=hour,
        end=hour + dt.timedelta(hours=1),
        intensity_g_per_kwh=value,
        kind=kind,
        source=source,
        accounting=accounting,
    )


class TestQualityLadder(unittest.TestCase):
    """The vocabulary itself: better data must outrank worse data."""

    def test_ranks_are_ordered_best_first(self):
        self.assertGreater(quality_rank("actual"), quality_rank("estimated"))
        self.assertGreater(quality_rank("estimated"), quality_rank("forecast"))
        self.assertGreater(quality_rank("forecast"), quality_rank("stale"))
        self.assertGreater(quality_rank("stale"), quality_rank("fallback"))

    def test_missing_and_unrecognised_labels_are_not_measurements(self):
        # A sample written before labels existed, or by a provider that grows
        # a new vocabulary word, must not outrank a real forecast.
        self.assertEqual(quality_rank(None), quality_rank("unknown"))
        self.assertEqual(quality_rank("brand_new_thing"), quality_rank("unknown"))
        self.assertLess(quality_rank("unknown"), quality_rank("forecast"))


class TestUpgradeNeverPoison(unittest.TestCase):
    """``INSERT OR IGNORE`` meant the first writer owned the hour for good."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = CarbonCache(self.dir, role="coordinator")
        self.hour = dt.datetime.now(dt.timezone.utc)

    def test_better_value_replaces_weaker_one_in_the_same_hour(self):
        self.assertTrue(
            self.cache.put("FR", self.hour, IntensityValue(400.0, "forecast"))
        )
        self.assertTrue(
            self.cache.put("FR", self.hour, IntensityValue(55.0, "estimated"))
        )
        stored = self.cache.get("FR", self.hour)
        self.assertEqual(stored.value, 55.0)
        self.assertEqual(stored.kind, "estimated")

    def test_weaker_value_does_not_overwrite_a_better_one(self):
        self.cache.put("FR", self.hour, IntensityValue(55.0, "actual"))
        self.assertFalse(
            self.cache.put("FR", self.hour, IntensityValue(300.0, "fallback"))
        )
        self.assertEqual(self.cache.get("FR", self.hour).value, 55.0)

    def test_equal_quality_does_not_churn_the_file(self):
        self.cache.put("FR", self.hour, IntensityValue(55.0, "estimated"))
        self.assertFalse(
            self.cache.put("FR", self.hour, IntensityValue(56.0, "estimated"))
        )

    def test_two_processes_racing_leave_the_better_answer(self):
        # The fetch lock is load shedding, not mutual exclusion: on NFS it can
        # fail entirely. Correctness must not depend on it, so a second writer
        # that ignores the lock still cannot poison the hour.
        other = CarbonCache(self.dir)
        self.cache.put("FR", self.hour, IntensityValue(500.0, "forecast"))
        other.put("FR", self.hour, IntensityValue(60.0, "actual"))
        self.cache.put("FR", self.hour, IntensityValue(510.0, "forecast"))
        self.assertEqual(self.cache.get("FR", self.hour).kind, "actual")


class TestBrokenCacheIsLoud(unittest.TestCase):
    """A cache that fails must be distinguishable from a cache that misses."""

    def test_unreadable_entry_is_logged_and_then_overwritten(self):
        cache = CarbonCache(tempfile.mkdtemp())
        hour = dt.datetime.now(dt.timezone.utc)
        cache.put("FR", hour, IntensityValue(55.0, "estimated"))
        with open(cache._slot_path("FR", hour), "w") as f:
            f.write("{ truncated")

        with self.assertLogs("pype.carbon", level=logging.WARNING) as logs:
            self.assertIsNone(cache.get("FR", hour))
        self.assertTrue(any("unreadable" in line for line in logs.output))

        # A corrupt file is not a poisoned hour: the next value simply wins.
        self.assertTrue(cache.put("FR", hour, IntensityValue(60.0, "actual")))
        self.assertEqual(cache.get("FR", hour).kind, "actual")

    def test_unwritable_cache_warns_once_and_keeps_going(self):
        unwritable = os.path.join(tempfile.mkdtemp(), "nested")
        with open(unwritable, "w") as f:  # a file where a directory is wanted
            f.write("")
        with self.assertLogs("pype.carbon", level=logging.WARNING) as logs:
            cache = CarbonCache(unwritable)
        self.assertFalse(cache._usable)
        self.assertTrue(any("unusable" in line for line in logs.output))

        # Still answers, still never raises; it just cannot share.
        self.assertIsNone(cache.get("FR", dt.datetime.now(dt.timezone.utc)))
        self.assertFalse(
            cache.put("FR", dt.datetime.now(dt.timezone.utc), IntensityValue(1.0))
        )

    def test_unusable_cache_holds_its_memo_for_the_whole_hour(self):
        # With no shared file every process fetches for itself, so the memo
        # must not expire at each checkpoint or one broken filesystem becomes
        # three times the API traffic.
        unwritable = os.path.join(tempfile.mkdtemp(), "nested")
        open(unwritable, "w").close()
        cache = CarbonCache(unwritable)
        now = dt.datetime.now(dt.timezone.utc).replace(minute=5)
        deadline = cache._memo_deadline(now)
        self.assertEqual(deadline.minute, 0)
        self.assertEqual(deadline.hour, (now.hour + 1) % 24)


class TestCheckpointsAndRoles(unittest.TestCase):
    """When a process may call the API, and who gets there first."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.now = dt.datetime.now(dt.timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )

    def test_coordinator_may_attempt_immediately_at_a_checkpoint(self):
        coordinator = CarbonCache(self.dir, role="coordinator")
        for minute in (0, 20, 40):
            self.assertTrue(coordinator._may_attempt(self.now.replace(minute=minute)))

    def test_worker_waits_out_the_grace_so_the_coordinator_goes_first(self):
        worker = CarbonCache(self.dir, role="worker")
        self.assertFalse(worker._may_attempt(self.now.replace(minute=20)))
        # ... and takes over once the grace has passed, with no knowledge of
        # whether a coordinator exists or is still alive.
        later = self.now.replace(minute=20) + dt.timedelta(seconds=125)
        self.assertTrue(worker._may_attempt(later))

    def test_memo_expires_at_the_next_checkpoint_not_at_the_hour(self):
        # This is the prerequisite for retrying: the old cache memoised the
        # result — including a failure — until the clock hour rolled over.
        coordinator = CarbonCache(self.dir, role="coordinator")
        deadline = coordinator._memo_deadline(self.now.replace(minute=5))
        self.assertEqual(deadline.minute, 20)

    def test_second_process_does_not_call_the_api_while_the_lock_is_held(self):
        first = CarbonCache(self.dir, role="coordinator")
        second = CarbonCache(self.dir, role="coordinator")
        self.assertTrue(first._try_lock("FR", self.now))
        with mock.patch(
            "pype.utils.carbon.fetch_intensity", side_effect=AssertionError("called")
        ):
            self.assertIsNone(second.refresh("FR"))

    def test_a_stale_lock_is_taken_over(self):
        # A process killed mid-fetch must not hold the hour hostage.
        cache = CarbonCache(self.dir, role="coordinator")
        self.assertTrue(cache._try_lock("FR", self.now))
        lock = cache._lock_path("FR", self.now)
        os.utime(lock, (0, 0))
        self.assertTrue(CarbonCache(self.dir)._try_lock("FR", self.now))


class TestRefreshLadder(unittest.TestCase):
    """What ``get_current`` returns, and what it refuses to claim."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = CarbonCache(self.dir, role="coordinator")
        self.now = dt.datetime.now(dt.timezone.utc)

    def test_a_good_cached_value_costs_no_api_call(self):
        self.cache.put("FR", self.now, IntensityValue(55.0, "estimated"))
        with mock.patch(
            "pype.utils.carbon.fetch_intensity", side_effect=AssertionError("called")
        ):
            value = self.cache.get_current("FR")
        self.assertEqual(value.value, 55.0)

    def test_a_forecast_is_upgraded_within_the_hour(self):
        # compute.bio computes the fresh value at :05 and the solve takes time,
        # so the :00 answer is routinely the day-ahead forecast. Settling for
        # it was the whole problem.
        self.cache.put("FR", self.now, IntensityValue(400.0, "forecast"))
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            return_value=(record(55.0, "estimated"), []),
        ):
            value = self.cache.get_current("FR")
        self.assertEqual(value.kind, "estimated")
        self.assertEqual(value.value, 55.0)

    def test_an_estimate_is_good_enough_to_stop_asking(self):
        # The target is age-aware: for the hour we are *in*, "estimated" is
        # the best obtainable answer from ENTSO-E and compute.bio alike.
        # Targeting "actual" would retry at every checkpoint all hour.
        self.cache.put("FR", self.now, IntensityValue(55.0, "estimated"))
        with mock.patch(
            "pype.utils.carbon.fetch_intensity", side_effect=AssertionError("called")
        ) as fetch:
            self.cache.get_current("FR")
        fetch.assert_not_called()

    def test_a_failed_fetch_is_not_locked_in_for_the_hour(self):
        # The old cache memoised the result of ``refresh`` — ``None``
        # included — until the clock hour rolled over, so a process that asked
        # at :00:05 and found nothing had no carbon data until the next hour.
        with mock.patch("pype.utils.carbon.fetch_intensity", return_value=None):
            self.assertIsNone(self.cache.get_current("FR"))
        end_of_hour = self.now.replace(
            minute=0, second=0, microsecond=0
        ) + dt.timedelta(hours=1)
        self.assertLess(self.cache._memo_until, end_of_hour)

        # Once it expires, whatever another process wrote in the meantime is
        # picked up without another API call.
        self.cache._memo_until = None
        self.cache.put("FR", self.now, IntensityValue(55.0, "estimated"))
        with mock.patch(
            "pype.utils.carbon.fetch_intensity", side_effect=AssertionError("called")
        ):
            self.assertEqual(self.cache.get_current("FR").value, 55.0)

    def test_a_value_for_an_earlier_hour_is_labelled_stale(self):
        # The AU and Electricity Maps providers can both return the last
        # settled interval, which may be hours old. One rule in the cache
        # covers every provider instead of auditing each one.
        old = self.now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(
            hours=2
        )
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            return_value=(record(70.0, "actual", hour=old), []),
        ):
            value = self.cache.get_current("FR")
        self.assertEqual(value.kind, "stale")
        self.assertEqual(value.value, 70.0)
        # It is filed under the hour it describes, not the current one.
        self.assertEqual(self.cache.get("FR", old).kind, "actual")
        self.assertIsNone(self.cache.get("FR", self.now))

    def test_a_recent_past_hour_beats_having_nothing(self):
        self.cache.put(
            "FR", self.now - dt.timedelta(hours=1), IntensityValue(70.0, "actual")
        )
        with mock.patch("pype.utils.carbon.fetch_intensity", return_value=None):
            value = self.cache.get_current("FR")
        self.assertEqual(value.kind, "stale")
        self.assertEqual(value.value, 70.0)

    def test_nothing_obtainable_returns_nothing_never_a_constant(self):
        # The flat 300 default belongs to the caller, which labels it
        # "fallback". The cache never invents a number.
        with mock.patch("pype.utils.carbon.fetch_intensity", return_value=None):
            self.assertIsNone(self.cache.get_current("FR"))

    def test_forecast_slots_are_stored_at_forecast_quality(self):
        future = self.now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(
            hours=3
        )
        slots = [
            {
                "timestamp": future,
                "co2_g_per_kwh": 120.0,
                "kind": "forecast",
                "source": "entsoe",
                "accounting": "production",
            }
        ]
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            return_value=(record(55.0, "estimated"), slots),
        ):
            self.cache.get_current("FR")
        self.assertEqual(self.cache.get("FR", future).kind, "forecast")
        # ... and the forecast for an hour can still be corrected later.
        self.assertTrue(self.cache.put("FR", future, IntensityValue(90.0, "actual")))

    def test_accounting_travels_with_the_value(self):
        # Production and consumption intensities are different answers for the
        # same zone and hour; a consumer must be able to tell them apart.
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            return_value=(record(55.0, "estimated", accounting="consumption"), []),
        ):
            value = self.cache.get_current("FR")
        self.assertEqual(value.accounting, "consumption")


class TestCoverageAccounting(unittest.TestCase):
    """A single CO2 number of unknown provenance is what we are replacing."""

    @staticmethod
    def samples(*kinds, step=60.0):
        out = []
        for i, kind in enumerate(kinds):
            sample = {
                "elapsed_seconds": i * step,
                "cpu_percent": 100.0,
                "memory_rss_mb": 1024.0,
            }
            if kind is not None:
                sample["co2_g_per_kwh"] = 100.0
                sample["co2_kind"] = kind
            out.append(sample)
        # A trailing sample closes the last interval.
        out.append({"elapsed_seconds": len(kinds) * step, "cpu_percent": 0.0})
        return out

    def test_seconds_are_attributed_per_quality(self):
        result = estimate_job_co2_from_samples(
            self.samples("actual", "actual", "forecast", "forecast")
        )
        coverage = result["intensity_coverage"]
        self.assertEqual(coverage["actual"], 120.0)
        self.assertEqual(coverage["forecast"], 120.0)
        self.assertEqual(result["measured_fraction"], 0.5)

    def test_old_samples_without_a_label_are_not_counted_as_measured(self):
        # A resumed run mixes samples written before and after the label
        # existed, so this is the common case, not an edge one.
        result = estimate_job_co2_from_samples(self.samples(None, None),
                                               fallback_intensity=None)
        self.assertEqual(result["measured_fraction"], 0.0)

        legacy = [
            {"elapsed_seconds": 0, "cpu_percent": 50.0, "co2_g_per_kwh": 100.0},
            {"elapsed_seconds": 60, "cpu_percent": 50.0, "co2_g_per_kwh": 100.0},
        ]
        result = estimate_job_co2_from_samples(legacy)
        self.assertEqual(result["intensity_coverage"], {"unknown": 60.0})
        self.assertGreater(result["co2_g"], 0)  # the value is still used

    def test_the_flat_default_is_reported_as_the_flat_default(self):
        result = estimate_job_co2_from_samples(
            self.samples(None, None), fallback_intensity=300.0
        )
        self.assertEqual(result["intensity_coverage"], {"fallback": 120.0})
        self.assertEqual(result["measured_fraction"], 0.0)
        self.assertGreater(result["co2_g"], 0)

    def test_intervals_with_no_intensity_keep_their_energy(self):
        # Energy is observed; attributing CO2 to it is not possible. The old
        # behaviour of counting the energy and skipping the CO2 is kept, and
        # is now visible as "none" in the coverage.
        result = estimate_job_co2_from_samples(
            self.samples(None, "actual"), fallback_intensity=None
        )
        coverage = result["intensity_coverage"]
        self.assertEqual(coverage["none"], 60.0)
        self.assertEqual(coverage["actual"], 60.0)
        self.assertGreater(result["energy_kwh"], 0)
        # Only the labelled interval is attributed, so the CO2 total covers
        # half the energy while the energy total covers all of it.
        self.assertEqual(result["measured_fraction"], 0.5)

    def test_measured_fraction_of_an_empty_tally_is_zero_not_a_crash(self):
        self.assertEqual(measured_fraction({}), 0.0)
        self.assertEqual(measured_fraction({"forecast": 0.0}), 0.0)


class TestPruning(unittest.TestCase):
    """A forecast fetch writes a day or two of files; something must clear them."""

    def test_old_hours_go_and_future_forecasts_stay(self):
        cache = CarbonCache(tempfile.mkdtemp(), role="coordinator")
        now = dt.datetime.now(dt.timezone.utc)
        old = now - dt.timedelta(days=30)
        ahead = now + dt.timedelta(days=1)
        for hour in (old, now, ahead):
            cache.put("FR", hour, IntensityValue(100.0, "forecast"))

        self.assertEqual(cache.prune(retention_days=7), 1)
        self.assertIsNone(cache.get("FR", old))
        self.assertIsNotNone(cache.get("FR", now))
        # A forecast cached ahead of time must survive until it is used.
        self.assertIsNotNone(cache.get("FR", ahead))

    def test_a_worker_does_not_walk_the_directory(self):
        # One listdir per snippet, on NFS, is exactly what this must not be.
        with mock.patch.object(CarbonCache, "prune") as prune:
            CarbonCache(tempfile.mkdtemp(), role="worker")
        prune.assert_not_called()


class TestValueSerialisation(unittest.TestCase):
    """Files outlive the code that wrote them."""

    def test_a_value_round_trips_through_the_cache_file(self):
        cache = CarbonCache(tempfile.mkdtemp())
        hour = dt.datetime.now(dt.timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        cache.put(
            "GB-LONDON",
            hour,
            IntensityValue(55.5, "actual", "uk", "consumption", hour),
        )
        stored = cache.get("GB-LONDON", hour)
        self.assertEqual(stored.value, 55.5)
        self.assertEqual(stored.kind, "actual")
        self.assertEqual(stored.source, "uk")
        self.assertEqual(stored.accounting, "consumption")
        self.assertEqual(stored.hour, hour)

    def test_a_file_written_before_labels_existed_reads_as_unknown(self):
        cache = CarbonCache(tempfile.mkdtemp())
        hour = dt.datetime.now(dt.timezone.utc)
        path = cache._slot_path("FR", hour)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"co2_g_per_kwh": 300.0}, f)
        stored = cache.get("FR", hour)
        self.assertEqual(stored.value, 300.0)
        self.assertEqual(stored.kind, "unknown")
        self.assertFalse(stored.measured)

    def test_zone_ids_with_separators_stay_inside_the_cache_directory(self):
        cache = CarbonCache(tempfile.mkdtemp())
        path = cache._slot_path("../../etc/FR", dt.datetime.now(dt.timezone.utc))
        self.assertTrue(
            os.path.abspath(path).startswith(os.path.abspath(cache.cache_dir))
        )


if __name__ == "__main__":
    unittest.main()
