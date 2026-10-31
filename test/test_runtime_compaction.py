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


def fake_storage(attached=1):
    """A storage api that can answer the one question a budget needs."""
    storage = mock.Mock()
    storage.count_attached_volumes.return_value = attached
    return storage


def queue_with(registry, **over):
    """A ScalewayQueue with only the fields compaction touches."""
    queue = ScalewayQueue.__new__(ScalewayQueue)
    queue.log = _log()
    queue._working_registry = registry
    queue._run_fingerprint = "abc123"
    queue._storage_api = fake_storage()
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


class TestAbsorbers(unittest.TestCase):
    """A bin an earlier pass wrote is offered as a target for later crumbs.

    Observed on a real run: 26 snapshots became one `pype-cmp` bin plus two more
    wasteful ones, and the bin's remaining room was never used because selection
    only ever looked below the billed floor. The result is bins side by side,
    each with space the next one never touches.
    """

    def candidates(self, registry):
        _, candidates, _ = queue_with(registry)._compaction_candidates()
        return candidates

    def with_bin(self, bin_size, wasteful=8):
        registry = harvest_entries(wasteful, 1_000_000)
        registry["/data/bin_0.bam"] = {
            "snapshot_id": "cmp-0",
            "in_snapshot_path": "data/bin_0.bam",
            "size_bytes": bin_size,
        }
        return registry

    def test_a_partly_filled_bin_is_offered_as_a_target(self):
        self.assertIn("cmp-0", self.candidates(self.with_bin(1_200_000_000)))

    def test_it_comes_last_so_a_truncated_pass_drops_it_first(self):
        """It recovers nothing by itself; the wasteful ones do."""
        self.assertEqual(
            self.candidates(self.with_bin(1_200_000_000))[-1], "cmp-0"
        )

    def test_a_bin_with_no_room_left_is_not_a_target(self):
        """Merging into it would not fit, so restoring it is pure cost."""
        self.assertNotIn("cmp-0", self.candidates(self.with_bin(1_950_000_000)))

    def test_only_one_absorber_per_pass(self):
        """Absorbing copies the absorber's own contents again for no direct
        recovery, so the cost is bounded and the next pass takes the next one."""
        registry = self.with_bin(1_100_000_000)
        registry["/data/bin_1.bam"] = {
            "snapshot_id": "cmp-1",
            "in_snapshot_path": "data/bin_1.bam",
            "size_bytes": 1_200_000_000,
        }
        candidates = self.candidates(registry)
        self.assertEqual(
            len([c for c in candidates if c.startswith("cmp-")]), 1
        )

    def test_the_smallest_absorber_is_chosen(self):
        """Most room, least copying."""
        registry = self.with_bin(1_600_000_000)
        registry["/data/bin_1.bam"] = {
            "snapshot_id": "cmp-1",
            "in_snapshot_path": "data/bin_1.bam",
            "size_bytes": 1_050_000_000,
        }
        self.assertIn("cmp-1", self.candidates(registry))
        self.assertNotIn("cmp-0", self.candidates(registry))

    def test_an_absorber_alone_is_not_a_reason_to_merge(self):
        """Without something wasteful to place in it there is nothing to gain,
        and a bin above the floor is billed for what it holds."""
        registry = {
            "/data/bin_0.bam": {
                "snapshot_id": "cmp-0",
                "in_snapshot_path": "data/bin_0.bam",
                "size_bytes": 1_200_000_000,
            }
        }
        self.assertEqual(self.candidates(registry), [])


class TestTheDrainHook(unittest.TestCase):
    def run_drained(self, registry, merged=3, drains_backlog=True, **over):
        """Drain with a stand-in merge that behaves like a completed one.

        A real merge leaves the registry with nothing more worth selecting, and
        the drain hook now runs passes until that is true, so a stand-in that
        changes nothing would be asked again.
        """
        queue = queue_with(registry, **over)

        def fake_merge(*args, **kwargs):
            if drains_backlog:
                registry.clear()
            return merged

        with mock.patch(
            "pype.pype_modules.queues.scaleway.merge_snapshots",
            side_effect=fake_merge,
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

    def test_a_backlog_too_big_for_one_pass_is_finished_in_several(self):
        """One pass is bounded by what the instance can attach at once.

        Waiting for the next drain point is what left the run that prompted
        this with three bins where one would have done.
        """
        registry = harvest_entries(30, 1_000_000)

        def merge_ten(*args, **kwargs):
            """Ten snapshots' worth of entries leave the selection each pass."""
            done = sorted({e["snapshot_id"] for e in registry.values()})[:10]
            for key in [
                k for k, e in registry.items() if e["snapshot_id"] in done
            ]:
                del registry[key]
            return len(done)

        queue = queue_with(registry)
        with mock.patch(
            "pype.pype_modules.queues.scaleway.merge_snapshots",
            side_effect=merge_ten,
        ) as merge, mock.patch(
            "pype.pype_modules.queues.scaleway._get_instance_id",
            return_value="srv-1",
        ):
            queue._on_queue_drained()
        self.assertGreater(merge.call_count, 1)

    def test_a_pass_that_merges_nothing_ends_the_drain(self):
        """Otherwise a candidate the merge declines would be retried forever."""
        _, merge = self.run_drained(
            harvest_entries(10, 1_000_000), merged=0, drains_backlog=False
        )
        merge.assert_called_once()

    def test_passes_are_bounded_even_if_every_one_claims_progress(self):
        from pype.pype_modules.queues.scaleway import _MAX_COMPACT_PASSES

        _, merge = self.run_drained(
            harvest_entries(10, 1_000_000), merged=2, drains_backlog=False
        )
        self.assertEqual(merge.call_count, _MAX_COMPACT_PASSES)

    def test_an_absorber_is_billed_for_what_it_holds(self):
        """Claiming the floor for it would fake a saving the merge would not
        make, and the merge's own "saved <= 0" guard reads these numbers."""
        registry = harvest_entries(8, 1_000_000)
        registry["/data/bin_0.bam"] = {
            "snapshot_id": "cmp-0",
            "in_snapshot_path": "data/bin_0.bam",
            "size_bytes": 1_400_000_000,
        }
        _, merge = self.run_drained(registry)
        billed = merge.call_args.kwargs["billed_per_snapshot"]
        self.assertEqual(billed["cmp-0"], 1_400_000_000)
        self.assertEqual(billed["snap-0"], _SNAPSHOT_FLOOR_BYTES)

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

    How many fit is now measured on the instance rather than assumed from a
    constant, because the answer differs between a coordinator carrying volumes
    of its own and a freshly booted worker.
    """

    def merge_call(self, count, attached=1, storage=None):
        from pype.pype_modules.queues.scaleway import merge_snapshots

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
            try:
                merged = merge_snapshots(
                    storage or fake_storage(attached),
                    "srv", mock.Mock(), {}, wasteful, log,
                    cap_bytes=2 * GB, name_prefix="pype-cmp-x",
                )
            except RuntimeError:
                merged = None  # stopped at the first restore, as intended
        return restored, log, merged

    def sources_offered(self, count, attached=1, storage=None):
        """How many sources the pass would have attached."""
        _, log, _ = self.merge_call(count, attached, storage)
        said = " ".join(str(c) for c in log.log.info.call_args_list)
        if "of %d snapshots this pass" % count in said:
            return int(said.split("Merging ")[1].split(" of ")[0])
        return count

    def test_a_pass_is_bounded_by_the_constant_when_the_instance_is_empty(self):
        from pype.pype_modules.queues.scaleway import _MAX_COMPACT_SOURCES

        self.assertEqual(self.sources_offered(40), _MAX_COMPACT_SOURCES)

    def test_a_loaded_instance_gets_a_smaller_pass(self):
        """Ten volumes already attached leave room for five, one of which is
        the destination the merge writes."""
        self.assertEqual(self.sources_offered(40, attached=10), 5)

    def test_a_full_instance_merges_nothing_and_says_so(self):
        restored, log, merged = self.merge_call(40, attached=15)
        self.assertEqual(restored, [])
        self.assertEqual(merged, 0)
        said = " ".join(str(c) for c in log.log.info.call_args_list)
        self.assertIn("room for", said)

    def test_an_unreadable_count_is_pessimistic_rather_than_hopeful(self):
        """Acting on a guessed-high budget is the failure this exists to stop."""
        storage = mock.Mock()
        storage.count_attached_volumes.side_effect = RuntimeError("HTTP 500")
        self.assertEqual(self.sources_offered(40, storage=storage), 2)

    def test_the_remainder_is_reported_not_dropped(self):
        from pype.pype_modules.queues.scaleway import _MAX_COMPACT_SOURCES

        _, log, _ = self.merge_call(40)
        said = " ".join(str(c) for c in log.log.info.call_args_list)
        self.assertIn(str(40 - _MAX_COMPACT_SOURCES), said)

    def test_a_small_batch_is_not_capped(self):
        _, log, _ = self.merge_call(3)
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


class TestBuildRestoresOneVolumePerSnapshot(unittest.TestCase):
    """Compaction packs programs into few snapshots; the build must not
    attach a volume per program anyway (16 volumes is the instance ceiling)."""

    def test_programs_sharing_a_snapshot_share_a_volume(self):
        import tempfile
        from pathlib import Path
        from pype.pype_modules.queues.scaleway import StorageBackend

        build = str(Path(tempfile.mkdtemp()) / "sif")
        backend = object.__new__(StorageBackend)
        backend.log = mock.MagicMock()
        backend._vol_ids, backend._mounts = [], []
        backend._registry = {
            f"p/programs/{k}": {
                "snapshot_id": "snap-1" if k < 3 else "snap-2",
                "in_snapshot_path": f"{build}/{k}.sif",
            }
            for k in range(4)
        }
        backend._manifest_add = lambda *a: None
        backend._provision_scratch = lambda *a: Path(tempfile.mkdtemp())
        backend._mount_overlay = lambda *a: None
        restored = []

        def restore(snap, prefix, lower, purpose):
            (lower / build.lstrip("/")).mkdir(parents=True)
            restored.append(snap)
            return f"vol-{snap}"

        backend._restore_or_reuse = restore
        backend.prepare_build([build], program_keys=list(backend._registry))
        self.assertEqual(restored, ["snap-1", "snap-2"])


class TestBuildRefusesAStaleMount(unittest.TestCase):
    def test_a_mounted_build_path_fails_before_any_volume_is_attached(self):
        from pype.pype_modules.queues.scaleway import StorageBackend
        from pype.exceptions import PypeError

        backend = object.__new__(StorageBackend)
        backend._restore_or_reuse = mock.Mock()
        with mock.patch("os.path.ismount", return_value=True):
            with self.assertRaises(PypeError):
                backend.prepare_build(["/opt/sif"], program_keys=["p/programs/a"])
        backend._restore_or_reuse.assert_not_called()
