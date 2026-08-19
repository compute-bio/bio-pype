"""The CPU power model: per-core watts, cores held and cores busy.

The property that matters most is the identity in
:class:`TestTheBenchmarkIdentity`: the model has to hand back exactly what
``benchmark_partition_power`` measured, under the conditions it measured it.
That is what ties the consumer of ``PYPE_POWER_*`` to its producer, and it is
the one thing here that cannot silently drift.
"""

import unittest

from pype.utils.carbon import (
    _MEMORY_W_PER_GB,
    _requested_ncpu,
    _with_per_core,
    estimate_power_w,
    pipeline_power_curve,
)

# A 96-core node measured at 450 W with every core busy and 100 W doing
# nothing, which is what the benchmark reports as whole-package figures.
NODE_CPUS = 96
NODE_LOADED_W = 450.0
NODE_IDLE_W = 100.0
LOADED_PER_CORE = NODE_LOADED_W / NODE_CPUS
IDLE_PER_CORE = NODE_IDLE_W / NODE_CPUS


def power(cores_busy, ncpu, **rc):
    """Model output for a job running *cores_busy* cores having asked *ncpu*."""
    consumption = {"cpu_percent_avg": cores_busy * 100.0}
    consumption.update(rc)
    return estimate_power_w(
        consumption,
        power_idle_w=IDLE_PER_CORE,
        power_loaded_w=LOADED_PER_CORE,
        ncpu=ncpu,
    )


class TestTheBenchmarkIdentity(unittest.TestCase):
    """Under benchmark conditions the model returns the measured figures."""

    def test_a_saturated_node_costs_exactly_what_was_measured(self):
        self.assertAlmostEqual(
            power(NODE_CPUS, NODE_CPUS), NODE_LOADED_W, places=9
        )

    def test_a_held_but_unused_node_costs_exactly_the_measured_idle(self):
        self.assertAlmostEqual(power(0, NODE_CPUS), NODE_IDLE_W, places=9)

    def test_per_core_conversion_round_trips(self):
        measured = _with_per_core(
            {"power_idle_w": NODE_IDLE_W, "power_loaded_w": NODE_LOADED_W},
            NODE_CPUS,
        )
        # What the operator copies into PYPE_POWER_* is what the model uses.
        self.assertAlmostEqual(
            measured["power_loaded_w_per_core"] * NODE_CPUS,
            NODE_LOADED_W,
            places=1,
        )
        self.assertAlmostEqual(
            measured["power_idle_w_per_core"] * NODE_CPUS,
            NODE_IDLE_W,
            places=1,
        )


class TestAJobIsChargedForItsShare(unittest.TestCase):
    """A job smaller than the node costs less than the node."""

    def test_sixteen_of_ninetysix_cores(self):
        # The whole point of the model: not the full 450 W of the node.
        self.assertAlmostEqual(power(16, 16), 75.0, places=6)

    def test_one_core_of_ninetysix(self):
        # One core held and busy: the static and dynamic terms sum to exactly
        # one core's loaded draw.
        self.assertAlmostEqual(power(1, 1), LOADED_PER_CORE, places=9)

    def test_a_smaller_job_never_costs_more_than_a_larger_one(self):
        previous = 0.0
        for cores in (1, 2, 4, 8, 16, 32, 64, 96):
            current = power(cores, cores)
            self.assertGreater(current, previous)
            previous = current
        self.assertAlmostEqual(previous, NODE_LOADED_W, places=6)


class TestCoresHeldButNotUsed(unittest.TestCase):
    """The static term exists so that waiting is not free."""

    def test_a_job_blocked_on_io_still_costs_its_reservation(self):
        # Sixteen cores reserved, nothing running on them.  A model driven by
        # utilisation alone reports zero here, which is the case this term is
        # for: an I/O bound step is not carbon free.
        self.assertAlmostEqual(power(0, 16), IDLE_PER_CORE * 16, places=9)
        self.assertGreater(power(0, 16), 0.0)

    def test_holding_more_costs_more_at_the_same_utilisation(self):
        self.assertGreater(power(2, 32), power(2, 4))


class TestOverrunIsChargedHonestly(unittest.TestCase):
    """Nothing stops a tool using more cores than it asked for."""

    def test_the_dynamic_term_follows_measurement_not_the_request(self):
        # Asked for 4, ran 20 threads: the energy was really burned, so the
        # estimate has to reflect 20 cores of work rather than 4.
        asked_four_ran_twenty = power(20, 4)
        asked_twenty_ran_twenty = power(20, 20)
        self.assertAlmostEqual(
            asked_four_ran_twenty, asked_twenty_ran_twenty, places=9
        )
        self.assertGreater(asked_four_ran_twenty, power(4, 4))

    def test_an_overrunning_job_carries_the_static_cost_of_what_it_took(self):
        # cores_held is max(request, measured), so occupying 20 cores is
        # charged as 20 cores of static draw, not the 4 it reserved.
        self.assertAlmostEqual(
            power(20, 4),
            IDLE_PER_CORE * 20 + (LOADED_PER_CORE - IDLE_PER_CORE) * 20,
            places=9,
        )


class TestAnUnknownRequest(unittest.TestCase):
    """With no ncpu the model assumes a job holds what it uses."""

    def test_none_degenerates_to_pure_utilisation(self):
        self.assertAlmostEqual(power(4, None), LOADED_PER_CORE * 4, places=9)

    def test_zero_and_missing_behave_the_same(self):
        self.assertAlmostEqual(power(4, 0), power(4, None), places=9)

    def test_a_well_formed_requirement_is_read(self):
        self.assertEqual(_requested_ncpu({"requirements": {"ncpu": 8}}), 8.0)

    def test_a_malformed_requirement_warns_rather_than_failing(self):
        # Every job in a well-formed runtime declares ncpu, so a missing one
        # means something upstream did not declare what it needed.  The
        # estimate carries on, but it must never do so quietly.
        for job in (
            {},
            {"requirements": {}},
            {"requirements": None},
            {"requirements": {"ncpu": "many"}},
            {"requirements": {"ncpu": None}},
        ):
            with self.subTest(job=job):
                with self.assertLogs("pype.carbon", level="WARNING") as caught:
                    self.assertIsNone(_requested_ncpu(job))
                self.assertTrue(caught.output)


class TestTheOtherTerms(unittest.TestCase):
    """GPU and memory are untouched by the CPU model."""

    def test_gpu_watts_are_added_as_measured(self):
        self.assertAlmostEqual(
            power(0, 0, gpu_power_w_avg=250.0), 250.0, places=9
        )

    def test_memory_is_added_per_gigabyte(self):
        self.assertAlmostEqual(
            power(0, 0, memory_rss_mb_avg=1024.0), _MEMORY_W_PER_GB, places=9
        )

    def test_nothing_running_costs_nothing(self):
        self.assertEqual(power(0, 0), 0.0)

    def test_a_negative_reading_does_not_produce_negative_power(self):
        self.assertEqual(power(-5, 0), 0.0)
        self.assertEqual(
            estimate_power_w(
                {}, power_idle_w=IDLE_PER_CORE,
                power_loaded_w=LOADED_PER_CORE, ncpu=0
            ),
            0.0,
        )


class TestTheDefaults(unittest.TestCase):
    """Unset watts fall back to the configured per-core values."""

    def test_omitting_both_uses_the_fallback(self):
        from pype.utils.carbon import (
            _DEFAULT_IDLE_W_PER_CORE,
            _DEFAULT_LOADED_W_PER_CORE,
        )

        # Four cores held and busy: both terms use the fallback, so the result
        # is four cores at the loaded figure.
        self.assertAlmostEqual(
            estimate_power_w({"cpu_percent_avg": 400.0}, ncpu=4),
            _DEFAULT_LOADED_W_PER_CORE * 4,
            places=9,
        )
        # Four cores held, none busy: the static term alone.
        self.assertAlmostEqual(
            estimate_power_w({"cpu_percent_avg": 0.0}, ncpu=4),
            _DEFAULT_IDLE_W_PER_CORE * 4,
            places=9,
        )

    def test_the_declared_defaults_describe_a_datacentre_core(self):
        # Not the resolved setting, which a developer's own config overrides,
        # but what ships: a server core, erring high.
        from pype.__config__ import env_vars

        self.assertEqual(env_vars["PYPE_POWER_IDLE_W"]["default"], 2.0)
        self.assertEqual(env_vars["PYPE_POWER_LOADED_W"]["default"], 6.0)
        self.assertNotIn("PYPE_CARBON_CPU_TDP_W", env_vars)


class TestThePipelineCurveUsesEachStepsRequest(unittest.TestCase):
    """A pipeline of differently sized steps is priced step by step."""

    def _job(self, ncpu, cpu_percent):
        return {
            "requirements": {"ncpu": ncpu},
            "resource_consumption": {
                "power_idle_w": IDLE_PER_CORE,
                "power_loaded_w": LOADED_PER_CORE,
                "duration_seconds": 3600.0,
                "cpu_percent_avg": cpu_percent,
            },
            "started_at": "2026-08-19T10:00:00+00:00",
            "resource_timeline": [],
        }

    def test_a_wide_step_costs_more_than_a_narrow_one(self):
        wide = pipeline_power_curve({"a": self._job(64, 6400.0)})
        narrow = pipeline_power_curve({"b": self._job(2, 200.0)})
        self.assertTrue(wide and narrow)
        self.assertGreater(
            max(b["power_w"] for b in wide),
            max(b["power_w"] for b in narrow),
        )

    def test_metadata_sections_are_skipped(self):
        curve = pipeline_power_curve(
            {
                "__pipeline_metadata__": {"run_name": "x"},
                "a": self._job(8, 800.0),
            }
        )
        self.assertTrue(curve)


if __name__ == "__main__":
    unittest.main()
