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
        self.assertEqual(
            quality_rank("brand_new_thing"), quality_rank("unknown")
        )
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

    def test_the_same_answer_again_does_not_churn_the_file(self):
        # Equal quality and the same number carries no information, so the
        # file is left alone. Cloud queues watch its mtime to decide when to
        # re-seed an instance, so a no-op write is not free.
        self.cache.put("FR", self.hour, IntensityValue(55.0, "estimated"))
        self.assertFalse(
            self.cache.put("FR", self.hour, IntensityValue(55.0, "estimated"))
        )

    def test_a_reissued_forecast_supersedes_an_older_one_of_equal_quality(self):
        # A forecast issued two days ahead and one issued twenty minutes ago
        # are both "forecast", so ranking alone leaves the stale one owning
        # the hour until an estimate arrives — which, on a provider that
        # publishes late, is not guaranteed to happen at all. A put is always
        # the newest thing in play, so a moved number wins.
        self.cache.put("FR", self.hour, IntensityValue(500.0, "forecast"))
        self.assertTrue(
            self.cache.put("FR", self.hour, IntensityValue(410.0, "forecast"))
        )
        self.assertEqual(self.cache.get("FR", self.hour).value, 410.0)

    def test_a_reissued_forecast_still_loses_to_a_better_label(self):
        self.cache.put("FR", self.hour, IntensityValue(60.0, "actual"))
        self.assertFalse(
            self.cache.put("FR", self.hour, IntensityValue(410.0, "forecast"))
        )
        self.assertEqual(self.cache.get("FR", self.hour).kind, "actual")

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
            cache.put(
                "FR", dt.datetime.now(dt.timezone.utc), IntensityValue(1.0)
            )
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
            self.assertTrue(
                coordinator._may_attempt(self.now.replace(minute=minute))
            )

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
            "pype.utils.carbon.fetch_intensity",
            side_effect=AssertionError("called"),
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
            "pype.utils.carbon.fetch_intensity",
            side_effect=AssertionError("called"),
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
            "pype.utils.carbon.fetch_intensity",
            side_effect=AssertionError("called"),
        ) as fetch:
            self.cache.get_current("FR")
        fetch.assert_not_called()

    def test_a_failed_fetch_is_not_locked_in_for_the_hour(self):
        # The old cache memoised the result of ``refresh`` — ``None``
        # included — until the clock hour rolled over, so a process that asked
        # at :00:05 and found nothing had no carbon data until the next hour.
        before = dt.datetime.now(dt.timezone.utc)
        with mock.patch("pype.utils.carbon.fetch_intensity", return_value=None):
            self.assertIsNone(self.cache.get_current("FR"))
        # Stated as "at most one checkpoint interval away" rather than
        # "before the end of the hour": the two are the same claim except in
        # the last window of the hour, where the next checkpoint *is* the hour
        # boundary and the stricter form fails on the wall clock alone.
        self.assertLessEqual(
            self.cache._memo_until - before, dt.timedelta(minutes=20)
        )

        # Once it expires, whatever another process wrote in the meantime is
        # picked up without another API call.
        self.cache._memo_until = None
        self.cache.put("FR", self.now, IntensityValue(55.0, "estimated"))
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            side_effect=AssertionError("called"),
        ):
            self.assertEqual(self.cache.get_current("FR").value, 55.0)

    def test_a_value_for_an_earlier_hour_is_labelled_stale(self):
        # The AU and Electricity Maps providers can both return the last
        # settled interval, which may be hours old. One rule in the cache
        # covers every provider instead of auditing each one.
        old = self.now.replace(
            minute=0, second=0, microsecond=0
        ) - dt.timedelta(hours=2)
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
            "FR",
            self.now - dt.timedelta(hours=1),
            IntensityValue(70.0, "actual"),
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
        future = self.now.replace(
            minute=0, second=0, microsecond=0
        ) + dt.timedelta(hours=3)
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
        self.assertTrue(
            self.cache.put("FR", future, IntensityValue(90.0, "actual"))
        )

    def test_accounting_travels_with_the_value(self):
        # Production and consumption intensities are different answers for the
        # same zone and hour; a consumer must be able to tell them apart.
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            return_value=(
                record(55.0, "estimated", accounting="consumption"),
                [],
            ),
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
        result = estimate_job_co2_from_samples(
            self.samples(None, None), fallback_intensity=None
        )
        self.assertEqual(result["measured_fraction"], 0.0)

        legacy = [
            {"elapsed_seconds": 0, "cpu_percent": 50.0, "co2_g_per_kwh": 100.0},
            {
                "elapsed_seconds": 60,
                "cpu_percent": 50.0,
                "co2_g_per_kwh": 100.0,
            },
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
        path = cache._slot_path(
            "../../etc/FR", dt.datetime.now(dt.timezone.utc)
        )
        self.assertTrue(
            os.path.abspath(path).startswith(os.path.abspath(cache.cache_dir))
        )


class TestWriterProvenance(unittest.TestCase):
    """Which process wrote an hour, recorded in the hour's own file.

    Diagnostic only, but with one file per hour it is the quickest way to see
    whether a coordinator, a worker taking over, or a seeded follower produced
    the value a run was charged at.
    """

    def _payload(self, cache, region, hour):
        with open(cache._slot_path(region, hour)) as f:
            return json.load(f)

    def test_the_role_that_wrote_an_hour_is_recorded(self):
        cache = CarbonCache(tempfile.mkdtemp(), role="coordinator")
        hour = dt.datetime.now(dt.timezone.utc)
        cache.put("FR", hour, IntensityValue(55.0, "forecast"))
        written = self._payload(cache, "FR", hour)
        self.assertEqual(written["written_by"], "coordinator")
        self.assertEqual(written["written_pid"], os.getpid())
        self.assertTrue(written["written_host"])

    def test_an_upgrade_names_whoever_improved_the_hour(self):
        shared = tempfile.mkdtemp()
        coordinator = CarbonCache(shared, role="coordinator")
        worker = CarbonCache(shared, role="worker")
        hour = dt.datetime.now(dt.timezone.utc)
        coordinator.put("FR", hour, IntensityValue(500.0, "forecast"))
        worker.put("FR", hour, IntensityValue(60.0, "actual"))
        self.assertEqual(
            self._payload(coordinator, "FR", hour)["written_by"], "worker"
        )

    def test_provenance_does_not_disturb_the_value(self):
        # The stamp is payload-only: it must never reach IntensityValue, or
        # every caller would have to thread it through.
        cache = CarbonCache(tempfile.mkdtemp())
        hour = dt.datetime.now(dt.timezone.utc)
        cache.put("FR", hour, IntensityValue(55.0, "estimated", source="test"))
        value = cache.get("FR", hour)
        self.assertEqual(
            (value.value, value.kind, value.source), (55.0, "estimated", "test")
        )


class TestManyProcessesOneCache(unittest.TestCase):
    """Coordinators and workers share one directory and one set of rules.

    The run lock is per run, so two pipelines on one host are two
    coordinators, both with a zero offset, arriving at every checkpoint in the
    same instant. That is the ordinary case on a login node, not a corner.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.hour = dt.datetime.now(dt.timezone.utc)

    def test_only_one_of_several_coordinators_calls_the_api(self):
        caches = [CarbonCache(self.dir, role="coordinator") for _ in range(5)]
        calls = []

        def counted(region, provider=None, **kwargs):
            calls.append(region)
            return record(60.0, "actual"), []

        with mock.patch(
            "pype.utils.carbon.fetch_intensity", side_effect=counted
        ):
            for cache in caches:
                cache.get_current("FR")
        self.assertEqual(len(calls), 1)

    def test_a_loser_re_reads_instead_of_serving_a_stale_value(self):
        # The interleaving that matters, and the only one that exercises the
        # re-read: the loser looks first and finds nothing, is then denied the
        # lock, and the winner's value lands while it is being denied. Without
        # the re-read it drops to stale or nothing and memoises that until the
        # next checkpoint, with the fresh value already on disk.
        winner = CarbonCache(self.dir, role="coordinator")
        loser = CarbonCache(self.dir, role="coordinator")
        loser.put(
            "FR",
            self.hour - dt.timedelta(hours=1),
            IntensityValue(90.0, "actual"),
        )

        def denied_while_the_winner_writes(region, hour):
            winner.put("FR", self.hour, IntensityValue(60.0, "actual"))
            return False

        with mock.patch.object(
            loser, "_try_lock", side_effect=denied_while_the_winner_writes
        ):
            with mock.patch(
                "pype.utils.carbon.fetch_intensity",
                side_effect=AssertionError("the loser must not call the API"),
            ):
                value = loser.get_current("FR")

        self.assertEqual(value.kind, "actual")
        self.assertEqual(value.value, 60.0)

    def test_several_coordinators_all_end_up_on_the_same_value(self):
        caches = [CarbonCache(self.dir, role="coordinator") for _ in range(4)]
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            side_effect=lambda *a, **k: (record(60.0, "actual"), []),
        ):
            results = [cache.get_current("FR") for cache in caches]
        for value in results:
            self.assertEqual(value.kind, "actual")
            self.assertEqual(value.value, 60.0)

    def test_a_worker_takes_over_when_the_coordinator_stops(self):
        # The coordinator writes one hour and dies. The worker has no way to
        # learn that and does not look: it simply finds the grace expired at
        # the next checkpoint and takes the lock.
        coordinator = CarbonCache(self.dir, role="coordinator")
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            side_effect=lambda *a, **k: (record(60.0, "actual"), []),
        ):
            coordinator.get_current("FR")

        worker = CarbonCache(self.dir, role="worker")
        checkpoint = self.hour.replace(minute=20, second=0, microsecond=0)
        self.assertFalse(worker._may_attempt(checkpoint))
        grace_expired = checkpoint + dt.timedelta(seconds=61 + 60)
        self.assertTrue(worker._may_attempt(grace_expired))

        next_hour = self.hour + dt.timedelta(hours=1)
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            side_effect=lambda *a, **k: (
                record(75.0, "actual", hour=next_hour),
                [],
            ),
        ):
            self.assertTrue(worker._try_lock("FR", next_hour))
            worker._release_lock("FR", next_hour)
            taken_over = worker.refresh("FR")
        self.assertIsNotNone(taken_over)

    def test_a_write_is_never_seen_half_finished(self):
        # os.replace onto a temp file in the same directory: a reader opens
        # either the old inode or the new one. This is why the read path takes
        # no lock at all.
        writer = CarbonCache(self.dir, role="coordinator")
        reader = CarbonCache(self.dir, role="worker")
        writer.put("FR", self.hour, IntensityValue(500.0, "forecast"))
        for _ in range(50):
            writer.put("FR", self.hour, IntensityValue(60.0, "actual"))
            writer.put("FR", self.hour, IntensityValue(61.0, "actual"))
            value = reader.get("FR", self.hour)
            self.assertIsNotNone(value)
            self.assertIn(value.value, (500.0, 60.0, 61.0))


class TestFollower(unittest.TestCase):
    """A cloud instance reads a seeded cache and never calls the API.

    Its cache is local to its own host, so the fetch-lock there is
    uncontended: it would shed nothing, and every instance in a run would call
    the API for itself.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.now = dt.datetime.now(dt.timezone.utc)

    def test_a_follower_never_attempts_whatever_the_time(self):
        follower = CarbonCache(self.dir, role="follower")
        for minute in (0, 20, 40, 59):
            self.assertFalse(
                follower._may_attempt(
                    self.now.replace(minute=minute, second=59)
                )
            )

    def test_a_follower_with_an_empty_cache_calls_nothing(self):
        follower = CarbonCache(self.dir, role="follower")
        with mock.patch(
            "pype.utils.carbon.fetch_intensity",
            side_effect=AssertionError("called"),
        ):
            self.assertIsNone(follower.get_current("FR"))

    def test_a_follower_reaches_back_further_than_a_worker(self):
        # compute.bio publishes no forecast, so an instance seeded at submit
        # has exactly one hour of data. A job outliving it must keep using a
        # real measurement of that grid rather than dropping to a constant,
        # and the label says plainly that is what happened.
        follower = CarbonCache(self.dir, role="follower")
        worker = CarbonCache(self.dir, role="worker")
        seeded = self.now - dt.timedelta(hours=6)
        follower.put("FR", seeded, IntensityValue(60.0, "actual"))

        carried = follower.get_current("FR")
        self.assertIsNotNone(carried)
        self.assertEqual(carried.kind, "stale")
        self.assertEqual(carried.value, 60.0)
        # A worker in the same directory can fetch, so it must not coast.
        self.assertIsNone(worker._most_recent("FR", self.now))

    def test_even_a_follower_gives_up_after_a_day(self):
        follower = CarbonCache(self.dir, role="follower")
        follower.put(
            "FR",
            self.now - dt.timedelta(hours=30),
            IntensityValue(60.0, "actual"),
        )
        self.assertIsNone(follower._most_recent("FR", self.now))

    def test_a_follower_does_not_walk_the_directory(self):
        with mock.patch.object(CarbonCache, "prune") as prune:
            CarbonCache(tempfile.mkdtemp(), role="follower")
        prune.assert_not_called()


class TestStrayTemporaries(unittest.TestCase):
    """A process killed between mkstemp and os.replace leaves a file behind."""

    def test_old_strays_are_collected_and_fresh_ones_are_left_alone(self):
        cache = CarbonCache(tempfile.mkdtemp(), role="coordinator")
        now = dt.datetime.now(dt.timezone.utc)
        cache.put("FR", now, IntensityValue(60.0, "actual"))
        region = cache._region_dir("FR")

        old_stray = os.path.join(region, ".tmp-abandoned.json")
        fresh_stray = os.path.join(region, ".tmp-inflight.json")
        for path in (old_stray, fresh_stray):
            with open(path, "w") as f:
                f.write("{}")
        os.utime(old_stray, (0, 0))

        cache.prune(retention_days=7)
        self.assertFalse(os.path.exists(old_stray))
        # Another process may be mid-write; its temporary file is not ours.
        self.assertTrue(os.path.exists(fresh_stray))
        self.assertIsNotNone(cache.get("FR", now))


if __name__ == "__main__":
    unittest.main()
