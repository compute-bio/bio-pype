"""The results harvest resolves where a final output's bytes actually are.

The verb is named for where results *go*, not where they come from: a Scaleway
run keeps them in snapshots, every other queue leaves them on the filesystem,
and an unfinished run has not produced some of them at all. That three-way
resolution, the object keys it produces and the coordinator lock it does or
does not take are the whole of the logic worth pinning; mounting a snapshot
and running rclone are stubbed.
"""

import contextlib
import json
import logging
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import yaml

from pype.exceptions import PipelineRunLockError
from pype.pype_modules.queues.scaleway import QueueAdmin, _rclone_remote_env
from pype.utils.logs import PipelineLogDir


def _log():
    logger = logging.getLogger("harvest-test")
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return types.SimpleNamespace(log=logger)


@contextlib.contextmanager
def stub_rclone():
    """Every path that would shell out to rclone, replaced at once.

    Listed exhaustively rather than patching subprocess: a new rclone call
    added to the verb then fails these tests loudly instead of silently
    reaching for a binary that is not installed on a dev machine.
    """
    where = "pype.pype_modules.queues.scaleway."
    with mock.patch(where + "_require_rclone"), mock.patch(
        where + "_rclone_remote_env", return_value={}
    ), mock.patch(where + "_rclone_check_bucket") as check, mock.patch(
        where + "_rclone_copy"
    ) as copy:
        yield types.SimpleNamespace(check_bucket=check, copy=copy)


class HarvestTestCase(unittest.TestCase):
    """A run directory holding the three files the verb reads."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.run_dir.mkdir()
        self.log = _log()
        self.admin = QueueAdmin()

    def write_run(self, rows, registry=None, jobs=None, run_name="my run"):
        """rows: (step_name, path, final). jobs: {step_name: status}."""
        runtime = {
            "__pipeline_metadata__": {
                "run_name": run_name,
                "queue_system": "scaleway",
            }
        }
        for index, (step, status) in enumerate((jobs or {}).items()):
            runtime[f"job{index}"] = {"name": step, "status": status}
        with open(self.run_dir / "pipeline_runtime.yaml", "wt") as f:
            yaml.safe_dump(runtime, f)

        with open(self.run_dir / "pipeline_outputs.tsv", "wt") as f:
            f.write("snippet_name\tstep_name\tresult_key\tpath\tfinal\n")
            for step, path, final in rows:
                f.write(f"snip\t{step}\tkey\t{path}\t{final}\n")

        if registry is not None:
            with open(self.run_dir / "snapshot_registry.json", "wt") as f:
                json.dump(registry, f)

        return str(self.run_dir / "pipeline_runtime.yaml")

    def args(self, runtime_yaml, **over):
        defaults = dict(
            runtime_yaml=runtime_yaml,
            bucket="results",
            prefix=None,
            force=False,
            dry_run=False,
            purge=False,
        )
        defaults.update(over)
        return types.SimpleNamespace(**defaults)

    def plan(self, runtime_yaml):
        run_dir = os.path.dirname(runtime_yaml)
        with open(runtime_yaml) as f:
            runtime = yaml.safe_load(f)
        return self.admin._plan_harvest(
            PipelineLogDir(run_dir), runtime, self.log
        )


class TestResolution(HarvestTestCase):
    def test_a_registry_entry_wins_and_names_its_snapshot(self):
        yml = self.write_run(
            [("step_a", "/data/a.bam", "true")],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                }
            },
            jobs={"step_a": "completed"},
        )
        (item,) = self.plan(yml)
        self.assertEqual(item["state"], "snapshot")
        self.assertEqual(item["snapshot_id"], "snap-1")
        self.assertEqual(item["in_snapshot_path"], "data/a.bam")

    def test_a_plain_file_is_harvested_with_no_registry_at_all(self):
        """An HPC run has no snapshot_registry.json and must still work."""
        local = self.run_dir / "result.vcf"
        local.write_text("x")
        yml = self.write_run(
            [("step_a", str(local), "true")], jobs={"step_a": "completed"}
        )
        (item,) = self.plan(yml)
        self.assertEqual(item["state"], "local")
        self.assertIsNone(item["snapshot_id"])

    def test_an_unproduced_output_is_missing_not_an_error(self):
        """The point of the verb: an unfinished run harvests what exists."""
        yml = self.write_run(
            [("step_a", "/data/never.tsv", "true")], jobs={"step_a": "pending"}
        )
        (item,) = self.plan(yml)
        self.assertEqual(item["state"], "missing")

    def test_non_final_rows_are_ignored(self):
        scratch = self.run_dir / "scratch.bin"
        scratch.write_text("x")
        final = self.run_dir / "keep.bam"
        final.write_text("x")
        yml = self.write_run(
            [
                ("step_a", str(scratch), "false"),
                ("step_a", str(final), "true"),
            ],
            jobs={"step_a": "completed"},
        )
        paths = [i["path"] for i in self.plan(yml)]
        self.assertEqual(paths, [str(final)])

    def test_a_path_claimed_twice_is_planned_once(self):
        """Batch and deduplicated steps repeat a path across manifest rows."""
        local = self.run_dir / "shared.bam"
        local.write_text("x")
        yml = self.write_run(
            [
                ("step_a", str(local), "true"),
                ("step_b", str(local), "true"),
            ],
            jobs={"step_a": "completed", "step_b": "completed"},
        )
        self.assertEqual(len(self.plan(yml)), 1)

    def test_the_status_of_the_producing_step_travels_with_the_output(self):
        """A step can fail after an earlier command already harvested."""
        local = self.run_dir / "partial.bam"
        local.write_text("x")
        yml = self.write_run(
            [("step_a", str(local), "true")], jobs={"step_a": "failed"}
        )
        (item,) = self.plan(yml)
        self.assertEqual(item["step_status"], "failed")

    def test_a_run_declaring_no_finals_plans_nothing(self):
        local = self.run_dir / "x.bam"
        local.write_text("x")
        yml = self.write_run(
            [("step_a", str(local), "false")], jobs={"step_a": "completed"}
        )
        self.assertEqual(self.plan(yml), [])

    def test_a_run_with_no_manifest_plans_nothing(self):
        yml = self.write_run([], jobs={})
        os.unlink(self.run_dir / "pipeline_outputs.tsv")
        self.assertEqual(self.plan(yml), [])


class TestKeys(HarvestTestCase):
    """Object keys are the file's own path, so the bucket mounts as a tree."""

    def harvest(self, yml, **over):
        with stub_rclone() as rclone:
            self.admin._harvest_results(self.args(yml, **over), self.log)
        return rclone.copy

    def test_a_local_file_keeps_its_absolute_path_under_the_prefix(self):
        local = self.run_dir / "out.bam"
        local.write_text("x")
        yml = self.write_run(
            [("step_a", str(local), "true")], jobs={"step_a": "completed"}
        )
        copy = self.harvest(yml, prefix="myrun")
        root, rel_paths, bucket, prefix = copy.call_args[0][:4]
        self.assertEqual(root, "/")
        self.assertEqual(rel_paths, [str(local).lstrip("/")])
        self.assertEqual((bucket, prefix), ("results", "myrun"))

    def test_the_default_prefix_is_the_run_name_and_a_fingerprint(self):
        local = self.run_dir / "out.bam"
        local.write_text("x")
        yml = self.write_run(
            [("step_a", str(local), "true")],
            jobs={"step_a": "completed"},
            run_name="Whole Genome Run",
        )
        copy = self.harvest(yml)
        prefix = copy.call_args[0][3]
        self.assertTrue(
            prefix.startswith("whole-genome-run-"), f"got {prefix!r}"
        )
        # A second run of the same pipeline in another directory must not
        # land on the first one's results.
        self.assertRegex(prefix, r"-[0-9a-f]{6}$")

    def test_a_bucket_is_required(self):
        yml = self.write_run([], jobs={})
        with self.assertRaises(Exception) as caught:
            with mock.patch.dict(os.environ, {}, clear=True):
                self.admin._harvest_results(
                    self.args(yml, bucket=None), self.log
                )
        self.assertIn("bucket", str(caught.exception).lower())


class TestTheLockIsOnlyTakenWhenSomethingIsMounted(HarvestTestCase):
    """The lock guards the snapshot mount, which is its only hazard.

    An HPC harvest touches no volumes, so it must not need a stopped
    coordinator; a Scaleway one must refuse while a coordinator is alive.
    """

    def hold_lock(self):
        """Write a lock file this process does not own."""
        import socket

        lock = PipelineLogDir(str(self.run_dir)).coordinator_lock
        with open(lock, "wt") as f:
            json.dump(
                {
                    "hostname": socket.gethostname(),
                    "pid": os.getpid(),
                    "job_id": None,
                },
                f,
            )
        return lock

    def test_a_local_only_harvest_ignores_a_live_coordinator(self):
        local = self.run_dir / "out.bam"
        local.write_text("x")
        yml = self.write_run(
            [("step_a", str(local), "true")], jobs={"step_a": "completed"}
        )
        self.hold_lock()
        with stub_rclone() as rclone:
            self.admin._harvest_results(self.args(yml), self.log)
        self.assertEqual(rclone.copy.call_count, 1)

    def test_a_snapshot_harvest_refuses_while_a_coordinator_is_alive(self):
        yml = self.write_run(
            [("step_a", "/data/a.bam", "true")],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                }
            },
            jobs={"step_a": "completed"},
        )
        self.hold_lock()
        with stub_rclone(), mock.patch(
            "pype.pype_modules.queues.scaleway.QueueAdmin."
            "_harvest_from_snapshots"
        ) as from_snapshots:
            with self.assertRaises(PipelineRunLockError):
                self.admin._harvest_results(self.args(yml), self.log)
        from_snapshots.assert_not_called()

    def test_force_proceeds_without_the_lock_and_leaves_it_alone(self):
        yml = self.write_run(
            [("step_a", "/data/a.bam", "true")],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                }
            },
            jobs={"step_a": "completed"},
        )
        lock = self.hold_lock()
        before = Path(lock).read_text()
        with stub_rclone(), mock.patch(
            "pype.pype_modules.queues.scaleway.QueueAdmin."
            "_harvest_from_snapshots",
            return_value=(1, []),
        ) as from_snapshots:
            self.admin._harvest_results(self.args(yml, force=True), self.log)
        from_snapshots.assert_called_once()
        # The running coordinator's lock must survive untouched: --force means
        # "proceed alongside", never "take over".
        self.assertEqual(Path(lock).read_text(), before)


class TestNothingFailsQuietly(HarvestTestCase):
    """A partial harvest reports what it lost and exits non-zero.

    The verb exists to collect what is available, so one unreadable source
    must not abandon the rest; but a harvest that delivered fewer results than
    it was asked for must never look like a clean one.
    """

    def snapshot_run(self, count=2):
        registry = {}
        rows = []
        for index in range(count):
            path = f"/data/out{index}.bam"
            rows.append((f"step_{index}", path, "true"))
            registry[path] = {
                "snapshot_id": f"snap-{index}",
                "in_snapshot_path": f"data/out{index}.bam",
            }
        return self.write_run(
            rows,
            registry=registry,
            jobs={f"step_{i}": "completed" for i in range(count)},
        )

    def test_one_unreadable_snapshot_does_not_abandon_the_others(self):
        yml = self.snapshot_run(count=2)

        def restore(storage, server_id, snap_id, name, mountpoint):
            if snap_id == "snap-0":
                raise RuntimeError("snapshot is gone")
            return "vol-1", "/dev/sdb"

        with stub_rclone() as rclone, mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            side_effect=restore,
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._discard_mounted_volume"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._get_instance_id",
            return_value="srv-1",
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.QueueAdmin._storage_api"
        ):
            with self.assertRaises(Exception) as caught:
                self.admin._harvest_results(self.args(yml), self.log)

        # The survivor was still uploaded ...
        self.assertEqual(rclone.copy.call_count, 1)
        # ... and the failure is named rather than swallowed.
        self.assertIn("snap-0", str(caught.exception))
        self.assertIn("1 of 2", str(caught.exception))

    def test_a_volume_that_never_attached_is_not_released(self):
        """_discard_mounted_volume on a None volume id would raise in cleanup,
        replacing the real error with a confusing one."""
        yml = self.snapshot_run(count=1)
        with stub_rclone(), mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            side_effect=RuntimeError("no capacity"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._discard_mounted_volume"
        ) as discard, mock.patch(
            "pype.pype_modules.queues.scaleway._get_instance_id",
            return_value="srv-1",
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.QueueAdmin._storage_api"
        ):
            with self.assertRaises(Exception) as caught:
                self.admin._harvest_results(self.args(yml), self.log)
        discard.assert_not_called()
        self.assertIn("snap-0", str(caught.exception))

    def test_an_entry_with_no_path_inside_its_snapshot_is_refused(self):
        """Silently dropping it would report a clean but incomplete harvest."""
        from pype.pype_modules.queues.scaleway import _rclone_copy

        with self.assertRaises(Exception) as caught:
            _rclone_copy("/mnt", ["a/b.bam", None], "bucket", "p", {}, self.log)
        self.assertIn("no path recorded", str(caught.exception))

    def test_the_bucket_is_checked_before_the_lock_or_any_mount(self):
        yml = self.snapshot_run(count=1)
        order = []
        with mock.patch(
            "pype.pype_modules.queues.scaleway._require_rclone"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._rclone_remote_env",
            return_value={},
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._rclone_check_bucket",
            side_effect=lambda *a: order.append("bucket"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.QueueAdmin."
            "_harvest_from_snapshots",
            side_effect=lambda *a: (order.append("mount"), (1, []))[1],
        ):
            self.admin._harvest_results(self.args(yml), self.log)
        self.assertEqual(order, ["bucket", "mount"])


class PurgeTestCase(HarvestTestCase):
    """--purge deletes a run's snapshots once the bucket demonstrably has the
    results.

    At that moment the snapshots are the only copy of everything the run
    produced, so the order is not negotiable: upload, read the bucket back, and
    only then delete. And a snapshot holds more than the finals: after
    compaction one bin carries several steps' outputs, intermediates included,
    which is what a resume needs.
    """

    def setUp(self):
        super().setUp()
        self.deleted = []
        self.storage = mock.Mock()
        self.storage.get_snapshot.return_value = {}
        self.storage.delete_snapshot.side_effect = self.deleted.append
        patcher = mock.patch.object(
            QueueAdmin, "_storage_api", return_value=self.storage
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # No profile registry in these runs unless a test writes one.
        registry = mock.patch(
            "pype.pype_modules.queues.scaleway._build_registry_snapshots",
            return_value=set(),
        )
        self.build_ids = registry.start()
        self.addCleanup(registry.stop)

    def run_with(self, listed, rows=None, registry=None, jobs=None, **over):
        """Harvest with --purge, the bucket answering with *listed* keys."""
        rows = rows or [("step_a", "/data/a.bam", "true")]
        registry = (
            registry
            if registry is not None
            else {
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                }
            }
        )
        yml = self.write_run(
            rows, registry=registry, jobs=jobs or {"step_a": "completed"}
        )
        lsjson = types.SimpleNamespace(
            returncode=0 if listed is not None else 1,
            stdout=json.dumps([{"Path": k} for k in (listed or [])]),
            stderr="no such bucket",
        )
        with stub_rclone(), mock.patch.object(
            QueueAdmin, "_harvest_from_snapshots", return_value=(1, [])
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.CoordinatorLock"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.subprocess.run",
            return_value=lsjson,
        ) as ran:
            self.admin._harvest_results(
                self.args(yml, purge=True, **over), self.log
            )
        return ran


class TestPurgeVerifiesBeforeDeleting(PurgeTestCase):
    def test_a_confirmed_upload_is_purged(self):
        self.run_with(["data/a.bam"])
        self.assertEqual(self.deleted, ["snap-1"])

    def test_the_bucket_is_read_back_rather_than_trusted(self):
        """rclone verifies the transfer it made, not that an object is there
        now, and this delete has no second chance."""
        ran = self.run_with(["data/a.bam"])
        self.assertIn("lsjson", ran.call_args.args[0])

    def test_an_absent_object_stops_the_delete(self):
        self.run_with(["data/something_else.bam"])
        self.assertEqual(self.deleted, [])

    def test_a_listing_that_fails_stops_the_delete(self):
        """Unverifiable is not verified."""
        self.run_with(None)
        self.assertEqual(self.deleted, [])

    def test_a_directory_output_counts_when_anything_is_under_it(self):
        self.run_with(
            ["data/out/chunk_0.bam", "data/out/chunk_1.bam"],
            rows=[("step_a", "/data/out", "true")],
            registry={
                "/data/out": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/out",
                }
            },
        )
        self.assertEqual(self.deleted, ["snap-1"])

    def test_an_empty_final_is_still_a_final(self):
        """A scene list with no scenes is legitimate, so size is never the
        test."""
        ran = self.run_with(["data/a.bam"])
        self.assertNotIn("--min-size", " ".join(ran.call_args.args[0]))
        self.assertEqual(self.deleted, ["snap-1"])


class TestPurgeRefusesAnythingLessThanAFinishedRun(PurgeTestCase):
    def test_an_unproduced_final_output_stops_it(self):
        self.run_with(
            ["data/a.bam"],
            rows=[
                ("step_a", "/data/a.bam", "true"),
                ("step_b", "/data/never.bam", "true"),
            ],
            jobs={"step_a": "completed", "step_b": "completed"},
        )
        self.assertEqual(self.deleted, [])

    def test_an_unfinished_job_stops_it(self):
        """Its intermediates live in these snapshots, and deleting them is what
        makes an unfinished run unfinishable."""
        self.run_with(
            ["data/a.bam"],
            jobs={"step_a": "completed", "step_b": "running"},
        )
        self.assertEqual(self.deleted, [])

    def test_a_failed_job_stops_it(self):
        self.run_with(
            ["data/a.bam"], jobs={"step_a": "completed", "step_b": "failed"}
        )
        self.assertEqual(self.deleted, [])

    def test_a_final_from_a_step_that_later_failed_stops_it(self):
        self.run_with(["data/a.bam"], jobs={"step_a": "failed"})
        self.assertEqual(self.deleted, [])

    def test_an_upload_failure_stops_it(self):
        yml = self.write_run(
            [("step_a", "/data/a.bam", "true")],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                }
            },
            jobs={"step_a": "completed"},
        )
        with stub_rclone(), mock.patch.object(
            QueueAdmin,
            "_harvest_from_snapshots",
            return_value=(0, ["snapshot snap-1"]),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.CoordinatorLock"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.subprocess.run"
        ) as ran:
            with self.assertRaises(Exception):
                self.admin._harvest_results(
                    self.args(yml, purge=True), self.log
                )
        self.assertEqual(self.deleted, [])
        # It never even asked the bucket.
        self.assertFalse(
            any("lsjson" in str(c) for c in ran.call_args_list)
        )

    def test_without_purge_nothing_is_ever_deleted(self):
        yml = self.write_run(
            [("step_a", "/data/a.bam", "true")],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                }
            },
            jobs={"step_a": "completed"},
        )
        with stub_rclone(), mock.patch.object(
            QueueAdmin, "_harvest_from_snapshots", return_value=(1, [])
        ), mock.patch("pype.pype_modules.queues.scaleway.CoordinatorLock"):
            self.admin._harvest_results(self.args(yml), self.log)
        self.assertEqual(self.deleted, [])


class TestPurgeNeverTouchesTheProfile(PurgeTestCase):
    """A run's saved registry is the *merged* view, so it names the profile
    build's snapshots too, and a program is indistinguishable from an output by
    key. Deleting one would leave the machine level registry, which no run
    rewrites, pointing at a snapshot that no longer exists."""

    def test_a_snapshot_the_build_owns_is_kept(self):
        self.build_ids.return_value = {"snap-prog"}
        self.run_with(
            ["data/a.bam", "opt/ffmpeg"],
            rows=[("step_a", "/data/a.bam", "true")],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                },
                "myprofile/programs/ffmpeg": {
                    "snapshot_id": "snap-prog",
                    "in_snapshot_path": "opt/ffmpeg",
                },
            },
        )
        self.assertEqual(self.deleted, ["snap-1"])

    def test_reference_data_is_kept_even_though_it_is_keyed_by_path(self):
        self.build_ids.return_value = {"snap-model"}
        self.run_with(
            ["data/a.bam"],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                },
                "/home/ubuntu/models/yolov8m.onnx": {
                    "snapshot_id": "snap-model",
                    "in_snapshot_path": "home/ubuntu/models/yolov8m.onnx",
                },
            },
        )
        self.assertEqual(self.deleted, ["snap-1"])

    def test_a_saved_registry_bundle_is_kept(self):
        """It is named by no registry, so the tag is the only thing that
        identifies the one snapshot that can rebuild a profile from nothing."""
        from pype.pype_modules.queues.scaleway import _REGISTRY_KIND_TAG

        self.storage.get_snapshot.side_effect = lambda s: (
            {"tags": [_REGISTRY_KIND_TAG]} if s == "snap-bundle" else {}
        )
        self.run_with(
            ["data/a.bam"],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                },
                "/whatever": {
                    "snapshot_id": "snap-bundle",
                    "in_snapshot_path": "x",
                },
            },
        )
        self.assertEqual(self.deleted, ["snap-1"])

    def test_a_referenced_snapshot_is_kept(self):
        """A volume restored from it still exists, so something is using it."""
        self.storage.get_snapshot.side_effect = lambda s: (
            {"references": [{"id": "vol-9"}]} if s == "snap-busy" else {}
        )
        self.run_with(
            ["data/a.bam"],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                },
                "/data/b.bam": {
                    "snapshot_id": "snap-busy",
                    "in_snapshot_path": "data/b.bam",
                },
            },
        )
        self.assertEqual(self.deleted, ["snap-1"])

    def test_a_snapshot_that_cannot_be_read_is_kept(self):
        self.storage.get_snapshot.side_effect = lambda s: (
            {} if s == "snap-1" else (_ for _ in ()).throw(RuntimeError("412"))
        )
        self.run_with(
            ["data/a.bam"],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                },
                "/data/b.bam": {
                    "snapshot_id": "snap-mystery",
                    "in_snapshot_path": "data/b.bam",
                },
            },
        )
        self.assertEqual(self.deleted, ["snap-1"])


class TestPurgeDryRun(PurgeTestCase):
    def test_a_dry_run_deletes_nothing_and_says_what_it_cannot_know(self):
        yml = self.write_run(
            [("step_a", "/data/a.bam", "true")],
            registry={
                "/data/a.bam": {
                    "snapshot_id": "snap-1",
                    "in_snapshot_path": "data/a.bam",
                }
            },
            jobs={"step_a": "completed"},
        )
        with mock.patch.object(self.log, "log") as logger:
            self.admin._harvest_results(
                self.args(yml, purge=True, dry_run=True), self.log
            )
        self.assertEqual(self.deleted, [])
        said = " ".join(str(c) for c in logger.info.call_args_list)
        self.assertIn("snap-1", said)
        self.assertIn("uploads nothing", said)


class TestRemoteConfiguration(unittest.TestCase):
    def test_the_endpoint_is_regional_while_the_queue_is_zonal(self):
        with mock.patch.dict(
            os.environ,
            {
                "SCW_ACCESS_KEY": "a",
                "SCW_SECRET_KEY": "s",
                "SCW_DEFAULT_ZONE": "fr-par-1",
            },
        ):
            env = _rclone_remote_env()
        self.assertEqual(env["RCLONE_CONFIG_SCW_REGION"], "fr-par")
        self.assertEqual(
            env["RCLONE_CONFIG_SCW_ENDPOINT"], "s3.fr-par.scw.cloud"
        )

    def test_a_missing_access_key_is_named(self):
        with mock.patch.dict(
            os.environ,
            {"SCW_SECRET_KEY": "s", "SCW_DEFAULT_ZONE": "fr-par-1"},
            clear=True,
        ):
            with self.assertRaises(Exception) as caught:
                _rclone_remote_env()
        self.assertIn("SCW_ACCESS_KEY", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
