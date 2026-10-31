"""A snippet cannot attach more volumes than its instance allows.

A Scaleway instance takes `_ATTACH_CEILING` volumes, its root included, and a
worker holds one per distinct input snapshot, one for the program its namespace
needs, one scratch volume for everything it writes, and one more while `harvest`
stages its outputs. Nothing counted them, so a step fanning in from more
producers than fit reached the API's `volumes.16: extra keys not allowed` from
inside `prepare_inputs`, in a message that said nothing about inputs.

That failure is worse than the compaction one that taught us the limit, because
it is deterministic: a resume re-ran the step and it failed identically, so the
run could never be finished. Runtime compaction was accidentally hiding it by
collapsing small snapshots, which is luck rather than design.

The excess is copied into a single volume instead, holding two slots at a time
however many snapshots there are.
"""

import types
import unittest
from pathlib import Path
from unittest import mock

from pype.exceptions import PypeError
from pype.pype_modules.queues.scaleway import (
    _ATTACH_BUDGET_FALLBACK,
    _ATTACH_CEILING,
    _SNIPPET_RESERVED_SLOTS,
    _attach_budget,
    StorageBackend,
)


def _log():
    return types.SimpleNamespace(log=mock.Mock())


class TestTheBudgetIsMeasured(unittest.TestCase):
    """Both callers used to work from a constant chosen to sit "well below" the
    ceiling. That is a guess in the one place a guess is expensive."""

    def budget(self, attached, reserve=1):
        api = mock.Mock()
        api.count_attached_volumes.return_value = attached
        return _attach_budget(api, "srv-1", reserve, _log())

    def test_an_empty_instance_has_room_for_almost_all_of_them(self):
        self.assertEqual(self.budget(1), _ATTACH_CEILING - 2)

    def test_what_the_instance_already_holds_is_subtracted(self):
        """A coordinator carries volumes of its own; a fresh worker does not."""
        self.assertEqual(self.budget(9), _ATTACH_CEILING - 10)

    def test_a_full_instance_reports_no_room_rather_than_a_negative(self):
        self.assertEqual(self.budget(_ATTACH_CEILING + 4), 0)

    def test_an_unreadable_count_is_pessimistic(self):
        api = mock.Mock()
        api.count_attached_volumes.side_effect = RuntimeError("HTTP 500")
        log = _log()
        self.assertEqual(
            _attach_budget(api, "srv-1", 1, log), _ATTACH_BUDGET_FALLBACK
        )
        self.assertTrue(log.log.warning.called)

    def test_an_answer_that_is_not_a_number_is_the_same_as_no_answer(self):
        """It must not raise out of a budget check."""
        api = mock.Mock()  # count_attached_volumes returns a Mock
        self.assertEqual(
            _attach_budget(api, "srv-1", 1, _log()), _ATTACH_BUDGET_FALLBACK
        )


class BackendTestCase(unittest.TestCase):
    def backend(self, attached=1):
        backend = StorageBackend.__new__(StorageBackend)
        backend.log = _log()
        backend._server_id = "srv-1"
        backend._storage_api = mock.Mock()
        backend._storage_api.count_attached_volumes.return_value = attached
        backend._storage_api.get_snapshot.side_effect = lambda s: {
            "size": 1_000_000_000
        }
        backend._lower_dirs = []
        backend._mounts = []
        backend._vol_ids = []
        backend._vol_meta = {}
        backend._manifest_add = mock.Mock()
        backend._manifest_remove = mock.Mock()
        return backend

    def snap_to_inputs(self, count):
        return {
            f"snap-{i}": [f"/data/out_{i}.bam"] for i in range(count)
        }


class TestChoosingWhatToMount(BackendTestCase):
    def test_the_usual_case_mounts_every_snapshot_directly(self):
        """One volume per input snapshot is the cheap path and the common one."""
        backend = self.backend()
        with mock.patch.object(backend, "_consolidate_inputs") as consolidate:
            mounted = backend._mountable_inputs(self.snap_to_inputs(4))
        self.assertEqual(len(mounted), 4)
        consolidate.assert_not_called()

    def test_no_inputs_asks_the_instance_nothing(self):
        backend = self.backend()
        self.assertEqual(backend._mountable_inputs({}), [])
        backend._storage_api.count_attached_volumes.assert_not_called()

    def test_the_excess_is_consolidated_rather_than_attached(self):
        backend = self.backend()
        with mock.patch.object(backend, "_consolidate_inputs") as consolidate:
            mounted = backend._mountable_inputs(self.snap_to_inputs(30))
        budget = _ATTACH_CEILING - 1 - _SNIPPET_RESERVED_SLOTS
        # Two of the budget go to the consolidation: the volume being written
        # and the one source mounted at a time.
        self.assertEqual(len(mounted), budget - 2)
        overflow = consolidate.call_args.args[0]
        self.assertEqual(len(mounted) + len(overflow), 30)

    def test_nothing_needed_by_the_step_is_dropped(self):
        """Every input snapshot is either mounted or copied, never skipped: a
        skipped one is a FileNotFoundError three steps away from its cause."""
        backend = self.backend()
        wanted = self.snap_to_inputs(30)
        with mock.patch.object(backend, "_consolidate_inputs") as consolidate:
            mounted = backend._mountable_inputs(wanted)
        overflow = consolidate.call_args.args[0]
        self.assertEqual(set(mounted) | set(overflow), set(wanted))

    def test_the_largest_snapshots_keep_their_own_volume(self):
        """What gets copied should be the cheapest data to copy."""
        backend = self.backend()
        sizes = {f"snap-{i}": (i + 1) * 1_000_000_000 for i in range(30)}
        backend._storage_api.get_snapshot.side_effect = lambda s: {
            "size": sizes[s]
        }
        with mock.patch.object(backend, "_consolidate_inputs") as consolidate:
            mounted = backend._mountable_inputs(self.snap_to_inputs(30))
        overflow = consolidate.call_args.args[0]
        self.assertGreater(
            min(sizes[s] for s in mounted), max(sizes[s] for s in overflow)
        )

    def test_a_loaded_instance_consolidates_more(self):
        backend = self.backend(attached=10)
        with mock.patch.object(backend, "_consolidate_inputs") as consolidate:
            mounted = backend._mountable_inputs(self.snap_to_inputs(30))
        self.assertEqual(len(mounted), _ATTACH_CEILING - 10 - 3 - 2)
        self.assertTrue(consolidate.called)

    def test_an_instance_with_no_room_at_all_says_so(self):
        """Rather than letting the API refuse an attach three frames deeper."""
        backend = self.backend(attached=_ATTACH_CEILING - 2)
        with self.assertRaises(PypeError) as ctx:
            backend._mountable_inputs(self.snap_to_inputs(6))
        message = str(ctx.exception)
        self.assertIn("attached volume", message)
        self.assertIn("6", message)


class TestConsolidating(BackendTestCase):
    """The overflow is copied into one volume, one source mounted at a time."""

    def consolidate(self, count=6, sizes=None, backend=None):
        backend = backend or self.backend()
        snap_ids = [f"snap-{i}" for i in range(count)]
        sizes = sizes or {s: 1_000_000_000 for s in snap_ids}
        events = []

        def provision(api, server, name, size_bytes, mount, inodes=None):
            events.append(("provision", size_bytes))
            return "vol-dest", "/dev/sdz"

        def restore(api, server, snap_id, name, mount):
            events.append(("attach", snap_id))
            return f"vol-{snap_id}", "/dev/sdx"

        def discard(api, server, vol_id, mount, log=None, context=""):
            events.append(("release", vol_id))

        with mock.patch(
            "pype.pype_modules.queues.scaleway._provision_and_mount",
            side_effect=provision,
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            side_effect=restore,
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._discard_mounted_volume",
            side_effect=discard,
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copytree"
        ) as copytree:
            backend._consolidate_inputs(snap_ids, sizes)
        return backend, events, copytree

    def peak_attached(self, events):
        """The most volumes held at once by the consolidation itself."""
        held, peak = 0, 0
        for kind, _ in events:
            held += 1 if kind in ("provision", "attach") else -1
            peak = max(peak, held)
        return peak

    def test_two_slots_are_held_at_a_time_whatever_the_count(self):
        """This is the whole point: the destination plus one source."""
        for count in (2, 6, 40):
            _, events, _ = self.consolidate(count)
            self.assertEqual(self.peak_attached(events), 2, f"{count} sources")

    def test_every_source_is_released_before_the_next_is_restored(self):
        _, events, _ = self.consolidate(4)
        attaches = [e for e in events if e[0] == "attach"]
        releases = [e for e in events if e[0] == "release"]
        self.assertEqual(len(attaches), 4)
        self.assertEqual(len(releases), 4)

    def test_a_failed_copy_still_releases_the_source(self):
        """A volume left attached bills until someone reads the invoice."""
        backend = self.backend()
        with mock.patch(
            "pype.pype_modules.queues.scaleway._provision_and_mount",
            return_value=("vol-dest", "/dev/sdz"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            return_value=("vol-src", "/dev/sdx"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._discard_mounted_volume"
        ) as discard, mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copytree",
            side_effect=OSError("No space left on device"),
        ):
            with self.assertRaises(OSError):
                backend._consolidate_inputs(["snap-0"], {"snap-0": 1})
        discard.assert_called_once()
        self.assertTrue(discard.call_args.args[2] == "vol-src")

    def test_the_destination_becomes_a_lower_dir(self):
        """Otherwise the copy is invisible to the overlay and the step fails
        looking for an input that was fetched successfully."""
        backend, _, _ = self.consolidate(3)
        self.assertEqual(len(backend._lower_dirs), 1)
        self.assertIn(backend._lower_dirs[0], backend._mounts)

    def test_the_destination_is_tracked_for_cleanup_and_in_the_manifest(self):
        backend, _, _ = self.consolidate(3)
        self.assertIn("vol-dest", backend._vol_ids)
        purposes = [c.args[1] for c in backend._manifest_add.call_args_list]
        self.assertIn("input-consolidated", purposes)

    def test_a_source_leaves_the_manifest_when_it_is_released(self):
        """It is gone; leaving it there sends the coordinator hunting for it."""
        backend, _, _ = self.consolidate(3)
        self.assertEqual(backend._manifest_remove.call_count, 3)

    def test_the_destination_is_sized_for_every_source(self):
        _, events, _ = self.consolidate(
            4, sizes={f"snap-{i}": 3_000_000_000 for i in range(4)}
        )
        size = next(s for kind, s in events if kind == "provision")
        self.assertGreaterEqual(size, 12_000_000_000)

    def test_an_unsized_source_is_charged_the_largest_size_seen(self):
        """Undersizing the destination is the one error with no recovery: the
        copy fails on ENOSPC after the data has been paid for twice."""
        sizes = {"snap-0": 8_000_000_000}  # snap-1 missing
        _, events, _ = self.consolidate(2, sizes=sizes)
        size = next(s for kind, s in events if kind == "provision")
        self.assertGreaterEqual(size, 16_000_000_000)

    def test_whole_trees_are_copied_so_companion_files_come_along(self):
        """A snippet reaches a `.fai` through the directory bound beside its
        `.fa`, and nothing names it anywhere. Copying only the declared paths
        would lose it, and `in_snapshot_path` has to stay valid too."""
        _, _, copytree = self.consolidate(3)
        self.assertEqual(copytree.call_count, 3)
        for call in copytree.call_args_list:
            self.assertTrue(call.kwargs["symlinks"])
            self.assertTrue(call.kwargs["dirs_exist_ok"])
            self.assertIsNotNone(call.kwargs.get("ignore"))


class TestPrepareInputsAsAWhole(BackendTestCase):
    """Whatever route an input took, the step sees the same overlay volumes."""

    def prepare(self, count, attached=1):
        backend = self.backend(attached=attached)
        backend._registry = mock.Mock()
        entries = {
            f"/data/out_{i}.bam": {
                "snapshot_id": f"snap-{i}",
                "in_snapshot_path": f"data/out_{i}.bam",
            }
            for i in range(count)
        }
        backend._registry.get.side_effect = entries.get
        backend._registry.data.return_value = entries
        volumes = []
        with mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            return_value=("vol-x", "/dev/sdx"),
        ), mock.patch.object(backend, "_consolidate_inputs") as consolidate:
            backend.prepare_inputs(list(entries), volumes)
        return backend, volumes, consolidate

    def test_every_input_gets_an_overlay_volume_when_all_are_mounted(self):
        _, volumes, _ = self.prepare(3)
        self.assertEqual(len(volumes), 3)

    def test_every_input_gets_one_when_most_were_consolidated(self):
        """The overlay volumes describe paths, not volumes, so the route the
        data took must not change them."""
        _, volumes, consolidate = self.prepare(30)
        self.assertTrue(consolidate.called)
        self.assertEqual(len(volumes), 30)
        self.assertEqual(
            {v.path for v in volumes},
            {f"/data/out_{i}.bam" for i in range(30)},
        )

    def test_an_input_outside_the_registry_is_left_at_its_real_path(self):
        backend = self.backend()
        backend._registry = mock.Mock()
        backend._registry.get.return_value = None
        backend._registry.data.return_value = {}
        volumes = []
        backend.prepare_inputs(["/data/local.bam"], volumes)
        self.assertEqual(volumes, [])
        self.assertTrue(backend.log.log.warning.called)


if __name__ == "__main__":
    unittest.main()
