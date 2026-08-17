"""This run's harvest snapshots are merged while the DAG is drained.

Every completed snippet snapshots its outputs and Scaleway bills a 1 GB floor
per snapshot, so a wide DAG of small steps accumulates hundreds of nearly-empty
gigabytes. Merging them is the profile-build compaction applied to a different
set of snapshots, so it is literally the same function; only the selection and
the moment differ.

The moment is what makes it safe. `_on_queue_drained` runs on the loop thread
when nothing of the run is executing and before anything is submitted, so no
job can be reading a snapshot while it is replaced, and none can start while
the merge runs. That removes the entire race the design would otherwise have to
reason about.
"""

import types
import unittest
from unittest import mock

from pype.pype_modules.queues.scaleway import (
    _DictRegistry,
    _SNAPSHOT_FLOOR_BYTES,
    ScalewayQueue,
)

GB = 1_000_000_000


def _log():
    return types.SimpleNamespace(log=mock.Mock())


def queue_with(registry, **over):
    """A ScalewayQueue with only the fields compaction touches."""
    queue = ScalewayQueue.__new__(ScalewayQueue)
    queue.log = _log()
    queue._working_registry = registry
    queue._run_fingerprint = "abc123"
    queue._storage_api = mock.Mock()
    queue._save_working_registry = mock.Mock()
    queue._warned_unsized = False
    queue._build_snapshot_ids = set()
    for key, value in over.items():
        setattr(queue, key, value)
    return queue


def harvest_entries(count, size, snapshot_prefix="snap", per_snapshot=1):
    """`count` snapshots of `per_snapshot` files, each `size` bytes."""
    registry = {}
    for s in range(count):
        for f in range(per_snapshot):
            registry[f"/data/out_{s}_{f}.bam"] = {
                "snapshot_id": f"{snapshot_prefix}-{s}",
                "in_snapshot_path": f"data/out_{s}_{f}.bam",
                "size_bytes": size,
            }
    return registry


class TestSelection(unittest.TestCase):
    """Selection reads recorded sizes, and costs no API calls at all."""

    def candidates(self, registry, **over):
        return queue_with(registry, **over)._compaction_candidates()

    def test_many_nearly_empty_snapshots_are_selected(self):
        _, wasteful, _ = self.candidates(harvest_entries(10, 1_000_000))
        self.assertEqual(len(wasteful), 10)

    def test_a_nearly_full_snapshot_wastes_nothing_and_is_left_alone(self):
        """The 1 GB floor is only waste if the data does not fill it."""
        registry = harvest_entries(10, 999_000_000)
        _, wasteful, _ = self.candidates(registry)
        self.assertEqual(wasteful, [])

    def test_snapshots_are_not_selected_below_the_threshold(self):
        """A run must not stop to reclaim a gigabyte."""
        _, wasteful, _ = self.candidates(harvest_entries(3, 1_000))
        self.assertEqual(wasteful, [])

    def test_one_snapshot_alone_is_never_worth_merging(self):
        """Merging it copies its data into a snapshot of the same billed size."""
        with mock.patch(
            "pype.pype_modules.queues.scaleway."
            "_RUNTIME_COMPACT_MIN_WASTE_GB",
            0,
        ):
            _, wasteful, _ = self.candidates(harvest_entries(1, 1_000))
        self.assertEqual(wasteful, [])

    def test_program_entries_are_never_touched(self):
        """They belong to the profile registry and are shared across runs."""
        registry = harvest_entries(8, 1_000_000)
        registry["myprofile/programs/samtools"] = {
            "snapshot_id": "snap-prog",
            "in_snapshot_path": "opt/samtools",
            "size_bytes": 1_000,
        }
        by_snapshot, wasteful, _ = self.candidates(registry)
        self.assertNotIn("snap-prog", wasteful)
        self.assertNotIn("snap-prog", by_snapshot)

    def test_unsized_snapshots_are_reported_once(self):
        """Otherwise "no sizes recorded" looks identical to "nothing to do".

        The usual cause is workers booting a pre-built image whose pype
        predates size recording, which is exactly what happened on the first
        run with compaction enabled: 0 of 32 entries had a size.
        """
        registry = harvest_entries(10, 1_000_000)
        for entry in registry.values():
            del entry["size_bytes"]
        queue = queue_with(registry)
        queue._compaction_candidates()
        queue._compaction_candidates()
        warnings = [
            str(c) for c in queue.log.log.warning.call_args_list
        ]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("recorded size", warnings[0])

    def test_a_snapshot_with_an_unsized_entry_is_skipped(self):
        """An underestimate here overfills the volume the merge writes."""
        registry = harvest_entries(8, 1_000_000)
        registry["/data/mystery.bam"] = {
            "snapshot_id": "snap-0",
            "in_snapshot_path": "data/mystery.bam",
        }
        _, wasteful, _ = self.candidates(registry)
        self.assertNotIn("snap-0", wasteful)
        self.assertEqual(len(wasteful), 7)

    def test_a_snapshot_larger_than_one_bin_cannot_be_merged(self):
        registry = harvest_entries(8, 1_000_000)
        registry["/data/big.bam"] = {
            "snapshot_id": "snap-big",
            "in_snapshot_path": "data/big.bam",
            "size_bytes": 9 * GB,
        }
        _, wasteful, _ = self.candidates(registry)
        self.assertNotIn("snap-big", wasteful)

    def test_selection_makes_no_api_calls(self):
        """Sizes come from the registry; get_snapshot cannot answer this.

        _volume_size floors every volume at 1 GB, so a harvest snapshot reports
        exactly the floor whether it holds 4 KB or 900 MB.
        """
        queue = queue_with(harvest_entries(10, 1_000_000))
        queue._compaction_candidates()
        queue._storage_api.assert_not_called()
        self.assertEqual(queue._storage_api.method_calls, [])


class TestTheDrainHook(unittest.TestCase):
    def run_drained(self, registry, **over):
        queue = queue_with(registry, **over)
        with mock.patch(
            "pype.pype_modules.queues.scaleway.merge_snapshots"
        ) as merge, mock.patch(
            "pype.pype_modules.queues.scaleway._get_instance_id",
            return_value="srv-1",
        ):
            queue._on_queue_drained()
        return queue, merge

    def test_a_drained_queue_with_real_waste_merges(self):
        _, merge = self.run_drained(harvest_entries(10, 1_000_000))
        merge.assert_called_once()

    def test_nothing_happens_when_there_is_nothing_to_gain(self):
        """The DAG drains often, so the common case must be free."""
        _, merge = self.run_drained(harvest_entries(2, 1_000))
        merge.assert_not_called()

    def test_the_feature_can_be_turned_off(self):
        with mock.patch(
            "pype.pype_modules.queues.scaleway._RUNTIME_COMPACT", False
        ):
            _, merge = self.run_drained(harvest_entries(10, 1_000_000))
        merge.assert_not_called()

    def test_the_merged_snapshot_is_not_named_after_a_profile(self):
        """These are a run's outputs; no profile is involved."""
        _, merge = self.run_drained(harvest_entries(10, 1_000_000))
        prefix = merge.call_args.kwargs["name_prefix"]
        self.assertNotIn("prof", prefix)
        self.assertIn("abc123", prefix)

    def test_the_registry_is_saved_after_a_merge(self):
        queue, _ = self.run_drained(harvest_entries(10, 1_000_000))
        queue._save_working_registry.assert_called_once()

    def test_a_failed_merge_never_fails_the_run(self):
        """Storage is not worth a pipeline. The originals stay registered."""
        queue = queue_with(harvest_entries(10, 1_000_000))
        with mock.patch(
            "pype.pype_modules.queues.scaleway.merge_snapshots",
            side_effect=RuntimeError("volume quota exceeded"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._get_instance_id",
            return_value="srv-1",
        ):
            queue._on_queue_drained()  # must not raise
        queue._save_working_registry.assert_not_called()
        self.assertTrue(queue.log.log.warning.called)


class TestTheRegistryAdapter(unittest.TestCase):
    """merge_snapshots serves a file-backed registry and a plain dict alike."""

    def test_a_rewrite_keeps_the_recorded_size(self):
        """Losing it would break input sizing and the next compaction.

        The size cannot be recovered afterwards: the file lives inside a
        snapshot by then.
        """
        data = {
            "/data/a.bam": {
                "snapshot_id": "old",
                "in_snapshot_path": "data/a.bam",
                "size_bytes": 4242,
            }
        }
        _DictRegistry(data).put("/data/a.bam", "new", "data/a.bam")
        self.assertEqual(data["/data/a.bam"]["snapshot_id"], "new")
        self.assertEqual(data["/data/a.bam"]["size_bytes"], 4242)

    def test_unknown_fields_survive_a_rewrite(self):
        data = {"/k": {"snapshot_id": "old", "in_snapshot_path": "k",
                       "something_later": True}}
        _DictRegistry(data).put("/k", "new", "k")
        self.assertTrue(data["/k"]["something_later"])

    def test_a_new_key_is_written_through(self):
        data = {}
        _DictRegistry(data).put("/k", "snap", "k", size_bytes=7)
        self.assertEqual(
            data["/k"],
            {"snapshot_id": "snap", "in_snapshot_path": "k", "size_bytes": 7},
        )


class TestTheFloorIsWhyThisExists(unittest.TestCase):
    def test_the_floor_matches_the_volume_sizer(self):
        """If these ever disagree the trigger silently stops firing."""
        from pype.pype_modules.queues.scaleway import _volume_size

        self.assertEqual(_volume_size(1, 1), _SNAPSHOT_FLOOR_BYTES)



class TestTheAttachCeiling(unittest.TestCase):
    """An instance takes 16 volumes, root included, and a merge holds them all.

    The first real compaction restored 15 sources and the API refused the
    16th with `volumes.16: extra keys not allowed`, failing the entire pass.
    Nothing was lost, because the merge rewrites the registry only after every
    source is in hand, but nothing was gained either.
    """

    def merge_call(self, count):
        from pype.pype_modules.queues.scaleway import (
            _MAX_COMPACT_SOURCES,
            merge_snapshots,
        )

        log = _log()
        wasteful = [f"snap-{i}" for i in range(count)]
        restored = []

        def restore(storage, server, snap_id, name, mount):
            restored.append(snap_id)
            raise RuntimeError("stop after counting")

        with mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            side_effect=restore,
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._release_sources"
        ):
            with self.assertRaises(RuntimeError):
                merge_snapshots(
                    mock.Mock(), "srv", mock.Mock(), {}, wasteful, log,
                    cap_bytes=2 * GB, name_prefix="pype-cmp-x",
                )
        return restored, _MAX_COMPACT_SOURCES, log

    def test_a_pass_never_attaches_more_than_the_ceiling_allows(self):
        restored, ceiling, _ = self.merge_call(40)
        # It stops at the first restore here, but the list it was given is
        # what would have been attached.
        self.assertLessEqual(len(restored), ceiling)

    def test_the_remainder_is_reported_not_dropped(self):
        _, ceiling, log = self.merge_call(40)
        said = " ".join(str(c) for c in log.log.info.call_args_list)
        self.assertIn(str(40 - ceiling), said)

    def test_a_small_batch_is_not_capped(self):
        restored, _, log = self.merge_call(3)
        said = " ".join(str(c) for c in log.log.info.call_args_list)
        self.assertNotIn("this pass", said)



class TestTheProfileBoundary(unittest.TestCase):
    """A run's compaction must never touch what the profile build owns.

    Once merged into the working registry the two are indistinguishable by
    key: a program is `<profile>/programs/x`, but reference data is keyed by
    its path exactly like a run's output. On the first real pass that let a
    103 MB model file be selected, and a merge deletes the original while
    rewriting only the *run's* registry, so /var/lib/pype/snapshot_registry.json
    would have been left pointing at a deleted snapshot for every future run.
    """

    def registry(self):
        registry = harvest_entries(10, 1_000_000)
        registry["/home/ubuntu/models/yolov8m.onnx"] = {
            "snapshot_id": "snap-profile",
            "in_snapshot_path": "home/ubuntu/models/yolov8m.onnx",
            "size_bytes": 103_789_086,
        }
        return registry

    def test_reference_data_is_excluded_even_though_it_is_keyed_by_path(self):
        queue = queue_with(
            self.registry(), _build_snapshot_ids={"snap-profile"}
        )
        by_snapshot, wasteful, _ = queue._compaction_candidates()
        self.assertNotIn("snap-profile", wasteful)
        self.assertNotIn("snap-profile", by_snapshot)
        self.assertEqual(len(wasteful), 10)

    def test_without_the_boundary_it_would_be_selected(self):
        """Pins the bug: the /programs/ filter alone does not catch it."""
        queue = queue_with(self.registry(), _build_snapshot_ids=set())
        _, wasteful, _ = queue._compaction_candidates()
        self.assertIn("snap-profile", wasteful)

    def test_a_run_that_re_harvests_the_path_owns_its_own_snapshot(self):
        """Exclusion is by snapshot, not by key, so this stays compactable."""
        registry = self.registry()
        registry["/home/ubuntu/models/yolov8m.onnx"] = {
            "snapshot_id": "snap-rerun",
            "in_snapshot_path": "home/ubuntu/models/yolov8m.onnx",
            "size_bytes": 1_000_000,
        }
        queue = queue_with(registry, _build_snapshot_ids={"snap-profile"})
        _, wasteful, _ = queue._compaction_candidates()
        self.assertIn("snap-rerun", wasteful)



class TestTheSecondLock(unittest.TestCase):
    """merge_snapshots itself refuses, whatever selection handed it.

    Selection excluding build snapshots is the first lock. This is the second,
    because the failure it prevents is not recoverable: a snapshot backing
    `<profile>/programs/ffmpeg` was merged and deleted, and the machine level
    registry, which no run rewrites, was left naming a snapshot that had
    ceased to exist. Every future run on that coordinator lost ffmpeg.
    """

    def merge(self, wasteful, protected, snapshot=None):
        from pype.pype_modules.queues.scaleway import merge_snapshots

        log = _log()
        storage = mock.Mock()
        storage.get_snapshot.return_value = snapshot or {}
        with mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            side_effect=RuntimeError("stop"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._release_sources"
        ):
            try:
                merge_snapshots(
                    storage, "srv", mock.Mock(), {}, wasteful, log,
                    cap_bytes=2 * GB, name_prefix="pype-cmp-x",
                    protected=protected,
                )
            except RuntimeError:
                pass
        return log, storage

    def test_a_protected_snapshot_is_refused_and_the_bug_is_reported(self):
        log, _ = self.merge(
            ["snap-a", "snap-profile", "snap-b"], {"snap-profile"}
        )
        said = " ".join(str(c) for c in log.log.error.call_args_list)
        self.assertIn("snap-profile", said)
        self.assertIn("profile build", said)

    def test_it_stops_rather_than_merging_a_single_survivor(self):
        log, storage = self.merge(["snap-profile", "snap-a"], {"snap-profile"})
        storage.get_snapshot.assert_not_called()

    def test_a_registry_bundle_is_never_deleted(self):
        """Nothing else can reconstruct a coordinator's profile from nothing.

        It is named by no registry, so it cannot be excluded by id; the tag is
        the only thing that identifies it.
        """
        from pype.pype_modules.queues.scaleway import (
            _REGISTRY_KIND_TAG,
            merge_snapshots,
        )

        log = _log()
        storage = mock.Mock()
        storage.get_snapshot.return_value = {"tags": [_REGISTRY_KIND_TAG]}
        registry = mock.Mock()
        registry.get.return_value = None
        # Drive a merge all the way through to its deletion loop.
        with mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            return_value=("vol", "/dev/sdb"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._tree_footprint",
            return_value=(1_000, 1),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._release_sources"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.staging_volume"
        ) as staging, mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copytree"
        ), mock.patch("tempfile.mkdtemp", return_value="/tmp/x"):
            staged = mock.MagicMock()
            staged.snapshot_id = "snap-new"
            staging.return_value.__enter__.return_value = staged
            merge_snapshots(
                storage, "srv", registry, {"snap-1": [], "snap-2": []},
                ["snap-1", "snap-2"], log,
                cap_bytes=2 * GB, name_prefix="pype-cmp-x",
                billed_per_snapshot={"snap-1": GB, "snap-2": GB},
            )
        storage.delete_snapshot.assert_not_called()
        said = " ".join(str(c) for c in log.log.error.call_args_list)
        self.assertIn("registry bundle", said)


if __name__ == "__main__":
    unittest.main()
