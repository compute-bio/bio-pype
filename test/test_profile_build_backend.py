"""A profile build reads its own results through the storage backend.

Under a cloud backend a reference file built during `pype profiles build`
lives in a snapshot and never lands on local disk, and the registry that
records it is written by a *different* StorageBackend instance than the one
the build holds. Both of those broke the build in ways that looked like the
build had not run: "missing result files" for a file that had just been
harvested, and "File ERROR" from a profile check that stat'ed the filesystem.
"""

import datetime as _dt
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

from pype.exceptions import PypeError
from pype.pype_modules.queues.scaleway import (
    _COMPACT_BUFFER,
    _DEFAULT_SNAPSHOT_REGISTRY,
    _pack_bins,
    _volume_size,
    _JOB_START_GRACE_S,
    _MARKER_EXIT_CODE,
    _MARKER_JOB_STARTED,
    _PROVISION_TIMEOUT_S,
    _WORKER_STATE_DIR,
    QueueAdmin,
    ScalewayCommandHandler,
    ScalewayQueue,
    SnapshotRegistry,
    StorageBackend,
)
from pype.utils.queue_base import BaseQueue
from pype.utils.runlock import CoordinatorLock
from pype.utils.queue_commands import QueueCommandHandler
from pype.utils.runtime import JobStatus
from pype.utils.overlay import (
    _BUILD_CONTEXT,
    get_build_context,
    set_build_context,
)
from pype.utils.logs import QueueLogDir
from pype.__config__ import load_config
from pype.utils.profiles import check_profile_files, program_artifact_dirs


class FakeProfile:
    def __init__(self, files=None, programs=None):
        self.files = files or {}
        self.programs = programs or {}


class FakeProgram:
    def __init__(self, namespace, path=None):
        self.namespace = namespace
        self.path = path


class TestSnapshotRegistryIsSharedState(unittest.TestCase):
    """The file on disk is the authority, not any instance's dict."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "snapshot_registry.json"
        self.addCleanup(self.tmp.cleanup)

    def test_a_long_lived_instance_sees_a_later_write(self):
        """The build holds one instance; the snippet's harvest writes another."""
        build = SnapshotRegistry(self.path)
        self.assertIsNone(build.get("/home/ubuntu/models/yolov8m.onnx"))

        snippet = SnapshotRegistry(self.path)
        snippet.put(
            "/home/ubuntu/models/yolov8m.onnx",
            "132aba38",
            "home/ubuntu/models/yolov8m.onnx",
        )

        entry = build.get("/home/ubuntu/models/yolov8m.onnx")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["snapshot_id"], "132aba38")

    def test_a_stale_instance_does_not_erase_a_newer_entry(self):
        """Whole-dict writes used to drop everything registered since load."""
        stale = SnapshotRegistry(self.path)
        stale.put("yolov8m/programs/ffmpeg", "snap-a", "/conda/ffmpeg")

        other = SnapshotRegistry(self.path)
        other.put("/home/ubuntu/models/yolov8m.onnx", "snap-b", "models/y.onnx")

        # `stale` has not looked at the file since before snap-b was written.
        # Defeat the re-read so this pins the merge in save() specifically:
        # mtime is the cheap guard, but on NFS attribute caching can hide a
        # change, and then merging is the only thing standing between a stale
        # instance and everything registered since it loaded.
        with mock.patch.object(SnapshotRegistry, "_refresh", lambda self: None):
            stale.put("yolov8m/programs/onnx", "snap-c", "/conda/onnx")

        on_disk = json.loads(self.path.read_text())
        self.assertEqual(
            set(on_disk),
            {
                "yolov8m/programs/ffmpeg",
                "/home/ubuntu/models/yolov8m.onnx",
                "yolov8m/programs/onnx",
            },
        )

    def test_a_corrupt_file_reads_as_empty_rather_than_raising(self):
        self.path.write_text("{ not json")
        self.assertIsNone(SnapshotRegistry(self.path).get("anything"))

    def test_no_temporary_files_are_left_behind(self):
        reg = SnapshotRegistry(self.path)
        reg.put("k", "snap", "in/snap")
        leftovers = [
            p.name for p in self.path.parent.iterdir() if p.name != self.path.name
        ]
        self.assertEqual(leftovers, [])


class TestCheckProfileFilesUsesTheBackend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = mock.MagicMock()

    def test_a_file_only_the_backend_can_see_is_found(self):
        """The cloud case: nothing on disk, but the backend has it."""
        profile = FakeProfile(files={"yolo_model": "/home/ubuntu/models/y.onnx"})
        backend = mock.Mock()
        backend.check_outputs.return_value = {
            "/home/ubuntu/models/y.onnx": 103_000_000
        }
        with mock.patch(
            "pype.utils.overlay._resolve_backend", return_value=backend
        ):
            result = check_profile_files(profile, self.log)
        self.assertTrue(result["yolo_model"]["success"])
        backend.check_outputs.assert_called_once_with(
            ["/home/ubuntu/models/y.onnx"]
        )

    def test_a_file_the_backend_cannot_find_fails(self):
        profile = FakeProfile(files={"yolo_model": "/home/ubuntu/models/y.onnx"})
        backend = mock.Mock()
        backend.check_outputs.return_value = {
            "/home/ubuntu/models/y.onnx": None
        }
        with mock.patch(
            "pype.utils.overlay._resolve_backend", return_value=backend
        ):
            result = check_profile_files(profile, self.log)
        self.assertFalse(result["yolo_model"]["success"])

    def test_direct_mode_behaviour_is_unchanged(self):
        """Files and directories on disk both pass, missing paths fail."""
        real_file = Path(self.tmp.name) / "ref.fa"
        real_file.write_text("ACGT")
        real_dir = Path(self.tmp.name) / "bundle"
        real_dir.mkdir()
        profile = FakeProfile(
            files={
                "ref": str(real_file),
                "bundle": str(real_dir),
                "absent": str(Path(self.tmp.name) / "nope"),
            }
        )
        result = check_profile_files(profile)
        self.assertTrue(result["ref"]["success"])
        self.assertTrue(result["bundle"]["success"])
        self.assertFalse(result["absent"]["success"])

    def test_an_empty_file_still_counts_as_present(self):
        """check_outputs reports 0 for an empty file; that is not 'missing'."""
        empty = Path(self.tmp.name) / "empty.txt"
        empty.touch()
        profile = FakeProfile(files={"empty": str(empty)})
        backend = mock.Mock()
        backend.check_outputs.return_value = {str(empty): 0}
        with mock.patch(
            "pype.utils.overlay._resolve_backend", return_value=backend
        ):
            result = check_profile_files(profile, self.log)
        self.assertTrue(result["empty"]["success"])


class TestProgramArtifactDirs(unittest.TestCase):
    def test_conda_env_parents_join_the_singularity_cache(self):
        """Listing only the cache is what left conda envs off the overlay."""
        profile = FakeProfile(
            programs={
                "ffmpeg": FakeProgram("conda@ffmpeg", "/home/ubuntu/conda_envs"),
                "scenedetect": FakeProgram(
                    "conda@env_scenedetect", "/home/ubuntu/conda_envs"
                ),
                "ffmpeg_docker": FakeProgram("docker@linuxserver/ffmpeg:8.0.1"),
                "grep": FakeProgram("path@/usr/bin"),
            }
        )
        with mock.patch(
            "pype.utils.profiles.PYPE_SINGULARITY_CACHE", "/opt/sif"
        ):
            dirs = program_artifact_dirs(profile)
        self.assertEqual(dirs, ["/opt/sif", "/home/ubuntu/conda_envs"])

    def test_a_conda_program_without_a_path_is_skipped(self):
        """Named envs (no -p) live in the conda installation, not a build path."""
        profile = FakeProfile(
            programs={"named": FakeProgram("conda@some_env", None)}
        )
        with mock.patch(
            "pype.utils.profiles.PYPE_SINGULARITY_CACHE", "/opt/sif"
        ):
            self.assertEqual(program_artifact_dirs(profile), ["/opt/sif"])


class TestBuildContext(unittest.TestCase):
    def setUp(self):
        self.addCleanup(_BUILD_CONTEXT.clear)
        _BUILD_CONTEXT.clear()

    def test_it_reaches_a_backend_built_later_and_elsewhere(self):
        """The snippet's backend is constructed deep inside Command.run()."""
        set_build_context(profile="yolov8m", step="yolo_model")
        self.assertEqual(
            get_build_context(), {"profile": "yolov8m", "step": "yolo_model"}
        )

    def test_a_partial_update_does_not_erase_the_rest(self):
        set_build_context(profile="yolov8m", run="build")
        set_build_context(step="yolo_model")
        self.assertEqual(get_build_context()["profile"], "yolov8m")
        self.assertEqual(get_build_context()["run"], "build")

    def test_none_values_are_dropped_not_stored(self):
        set_build_context(profile="yolov8m")
        set_build_context(profile=None, step="yolo_model")
        self.assertEqual(get_build_context()["profile"], "yolov8m")

    def test_the_getter_hands_out_a_copy(self):
        set_build_context(profile="yolov8m")
        get_build_context()["profile"] = "tampered"
        self.assertEqual(get_build_context()["profile"], "yolov8m")


class TestWorkersAreSeededFromTheBuildRegistry(unittest.TestCase):
    """The queue seeds workers from a registry the profile build never wrote to.

    `pype profiles build` writes programs and reference files to
    PYPE_SNAPSHOT_REGISTRY; the queue used to load only
    <run_dir>/snapshot_registry.json, which is empty on a fresh run. So a
    worker received no conda env and no image, and failed as a missing
    micromamba prefix with nothing pointing back here.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.build = self.root / "build_registry.json"
        self.run_local = self.root / "run" / "snapshot_registry.json"
        self.run_local.parent.mkdir()

        self.queue = ScalewayQueue.__new__(ScalewayQueue)
        self.queue.log = mock.MagicMock()
        self.queue._working_registry_path = str(self.run_local)

    def _load(self):
        with mock.patch(
            "pype.pype_modules.queues.scaleway.PYPE_SNAPSHOT_REGISTRY",
            str(self.build),
        ):
            return self.queue._load_working_registry()

    def test_program_entries_from_the_build_reach_the_worker(self):
        self.build.write_text(
            json.dumps(
                {
                    "yolov8m/programs/ffmpeg": {
                        "snapshot_id": "21595951",
                        "in_snapshot_path": "/home/ubuntu/conda_envs/ffmpeg",
                        "bind_path": "/home/ubuntu/conda_envs/ffmpeg",
                    }
                }
            )
        )
        self.assertIn("yolov8m/programs/ffmpeg", self._load())

    def test_this_runs_harvests_win_over_the_build(self):
        """A harvested output is newer than anything the build recorded."""
        self.build.write_text(
            json.dumps({"/data/out.bam": {"snapshot_id": "old"}})
        )
        self.run_local.write_text(
            json.dumps({"/data/out.bam": {"snapshot_id": "new"}})
        )
        self.assertEqual(self._load()["/data/out.bam"]["snapshot_id"], "new")

    def test_both_key_spaces_survive_the_merge(self):
        self.build.write_text(
            json.dumps({"yolov8m/programs/onnx": {"snapshot_id": "a"}})
        )
        self.run_local.write_text(
            json.dumps({"/data/chunk_000.mp4": {"snapshot_id": "b"}})
        )
        self.assertEqual(
            set(self._load()),
            {"yolov8m/programs/onnx", "/data/chunk_000.mp4"},
        )

    def test_a_missing_build_registry_is_not_an_error(self):
        """Direct-mode users and first runs have never written one."""
        self.run_local.write_text(json.dumps({"/data/x": {"snapshot_id": "b"}}))
        self.assertEqual(set(self._load()), {"/data/x"})

    def test_a_corrupt_build_registry_warns_rather_than_raising(self):
        self.build.write_text("{ truncated")
        self.run_local.write_text(json.dumps({"/data/x": {"snapshot_id": "b"}}))
        self.assertEqual(set(self._load()), {"/data/x"})
        self.assertTrue(self.queue.log.log.warning.called)


class TestRestoreProgramNamesWhatIsMissing(unittest.TestCase):
    """A staged namespace with no snapshot cannot possibly work."""

    def _backend(self, entry):
        backend = StorageBackend.__new__(StorageBackend)
        backend.log = mock.MagicMock()
        backend._registry = mock.Mock()
        backend._registry.get.return_value = entry
        return backend

    def test_a_missing_conda_env_raises_naming_the_key(self):
        backend = self._backend(None)
        with self.assertRaises(PypeError) as ctx:
            backend.restore_program("yolov8m", "ffmpeg", namespace_type="conda")
        self.assertIn("yolov8m/programs/ffmpeg", str(ctx.exception))

    def test_a_missing_image_raises_too(self):
        backend = self._backend(None)
        with self.assertRaises(PypeError):
            backend.restore_program(
                "yolov8m", "ffmpeg_docker", namespace_type="docker"
            )

    def test_a_path_namespace_has_nothing_to_restore(self):
        """path@ and env_module@ are never staged; silence is correct."""
        backend = self._backend(None)
        for namespace_type in ("path", "env_module"):
            backend.restore_program("yolov8m", "grep", namespace_type)
        backend.log.log.warning.assert_not_called()

    def test_an_unknown_namespace_type_does_not_raise(self):
        """Callers predating the argument must keep working."""
        backend = self._backend(None)
        backend.restore_program("yolov8m", "ffmpeg")


def cloud_init_queue():
    """A ScalewayQueue with only the fields _build_cloud_init reads."""
    queue = ScalewayQueue.__new__(ScalewayQueue)
    queue.log = mock.MagicMock()
    queue._working_registry = {}
    queue._secret_key = "secret"
    queue._project_id = None
    queue._zone = "fr-par-1"
    queue._workflow_slug = "wf"
    queue._run_fingerprint = "abc123"
    queue._ssh_pub_key = "ssh-rsa AAAA"
    queue._using_prebuilt_image = True
    return queue


class TestWorkerWritesTheStreamsEveryReaderExpects(unittest.TestCase):
    """A cloud job's output has to land where QueueLogDir says it lives.

    Sending it only to /var/lib/pype/job.log meant a failed job left no
    stderr anywhere the coordinator could reach: job.log is never rsynced and
    dies with the instance. It also left InstanceLogStream tailing files that
    were never created, so live streaming was a no-op.
    """

    def test_the_command_redirects_into_the_queue_log_dir(self):
        log_dir = "/home/ubuntu/logs/run_1/step_1"
        cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", log_dir)
        qlog = QueueLogDir(log_dir)
        self.assertIn(
            f"pype snippets foo > {qlog.stdout} 2> {qlog.stderr}", cloud_init
        )

    def test_the_log_dir_is_created_before_the_job_runs(self):
        log_dir = "/home/ubuntu/logs/run_1/step_1"
        cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", log_dir)
        script = cloud_init.replace("      ", "")
        self.assertLess(
            script.index(f"mkdir -p {log_dir}"),
            script.index("pype snippets foo >"),
        )

    def test_the_exit_code_still_reflects_the_command_not_the_redirect(self):
        cloud_init = cloud_init_queue()._build_cloud_init(
            "pype snippets foo", "/home/ubuntu/logs/run_1/step_1"
        )
        script = cloud_init.replace("      ", "")
        self.assertLess(
            script.index("pype snippets foo >"),
            script.index(f"echo $? > {_MARKER_EXIT_CODE}"),
        )

    def test_the_started_marker_is_touched_just_before_the_command(self):
        """A worker stuck in a wait loop otherwise looks identical to a busy one."""
        cloud_init = cloud_init_queue()._build_cloud_init(
            "pype snippets foo", "/home/ubuntu/logs/run_1/step_1"
        )
        script = cloud_init.replace("      ", "")
        self.assertLess(
            script.index(f"touch {_MARKER_JOB_STARTED}"),
            script.index("pype snippets foo >"),
        )

    def test_worker_state_lives_outside_tmp(self):
        """write_files stages in the init phase; runcmd runs minutes later."""
        cloud_init = cloud_init_queue()._build_cloud_init(
            "pype snippets foo", "/home/ubuntu/logs/run_1/step_1"
        )
        self.assertNotIn("/tmp/pype", cloud_init)

    def test_the_state_dir_is_owned_before_anything_writes_to_it(self):
        """cloud-init creates it root:root; the job's log redirect runs as ubuntu."""
        cloud_init = cloud_init_queue()._build_cloud_init(
            "pype snippets foo", "/home/ubuntu/logs/run_1/step_1"
        )
        self.assertLess(
            cloud_init.index(f"chown ubuntu:ubuntu {_WORKER_STATE_DIR}"),
            cloud_init.index("nohup"),
        )

    def test_a_job_without_a_log_dir_still_runs(self):
        """extract_log_path returns None when the command carries no --log."""
        cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", None)
        self.assertIn("mkdir -p /var/log/pype-jobs", cloud_init)
        self.assertNotIn("2> ", cloud_init)

    def test_paths_are_quoted(self):
        log_dir = "/home/ubuntu/logs/a b/step"
        cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", log_dir)
        self.assertIn("'/home/ubuntu/logs/a b/step'", cloud_init)


class TestTheExportBlockCarriesOnlyWhatTheCommandCannot(unittest.TestCase):
    """`SnippetRuntime.get_runtime` packs every non-default PYPE_* setting into
    the command, and an inline assignment beats an exported one. So a name in
    both is decided by the command, and repeating it here only makes the
    effective value harder to predict.
    """

    def build(self, command="pype snippets foo", **environment):
        with mock.patch.dict(os.environ, environment, clear=False):
            return cloud_init_queue()._build_cloud_init(command, None)

    def test_the_workflow_path_is_not_exported(self):
        """The command names it, and _sync_pype_modules puts the tree there."""
        self.assertNotIn("PYPE_MODULES", self.build())

    def test_the_registry_path_is_not_exported(self):
        self.assertNotIn("export PYPE_SNAPSHOT_REGISTRY", self.build())

    def test_the_carbon_settings_are_not_exported(self):
        """The command carries them when they are set."""
        cloud_init = self.build()
        self.assertNotIn("PYPE_CARBON_COUNTRY", cloud_init)
        self.assertNotIn("PYPE_CO2EQ_SRC", cloud_init)

    def test_the_credentials_stay_here(self):
        """Not PYPE_*, so the command's filter excludes them, and deliberately:
        a command string is stored in the runtime file and uploaded."""
        self.assertIn("export SCW_SECRET_KEY='secret'", self.build())

    def test_the_follower_role_stays_here(self):
        """The coordinator leaves it at its default, so nothing would travel,
        and an instance must never call the carbon API itself."""
        self.assertIn("export PYPE_CARBON_ROLE='follower'", self.build())

    def test_pype_home_stays_here(self):
        """Not in __config__'s env_vars, so it is never in a command."""
        self.assertIn("export PYPE_HOME=", self.build())

    def test_the_naming_context_stays_here(self):
        """Not settings at all: what the worker's StorageBackend names snapshots
        after."""
        self.assertIn("PYPE_SCW_RUN_FINGERPRINT='abc123'", self.build())


class TestTheRegistryIsWrittenWhereTheCommandLooksForIt(unittest.TestCase):
    def test_it_is_written_at_the_resolved_path(self):
        """The command carries PYPE_SNAPSHOT_REGISTRY and wins over any export,
        so cloud-init has to put the file where the command says it is, not at a
        translated worker path."""
        with mock.patch(
            "pype.pype_modules.queues.scaleway.PYPE_SNAPSHOT_REGISTRY",
            "/srv/pype/registry.json",
        ):
            cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", None)
        self.assertIn("- path: /srv/pype/registry.json", cloud_init)

    def test_the_default_is_the_usual_worker_path(self):
        with mock.patch(
            "pype.pype_modules.queues.scaleway.PYPE_SNAPSHOT_REGISTRY", None
        ):
            cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", None)
        self.assertIn(f"- path: {_DEFAULT_SNAPSHOT_REGISTRY}", cloud_init)


class TestScratchSizeReachesTheInstanceThatCreatesIt(unittest.TestCase):
    """No SCW_* knob can travel in the command (the filter is PYPE_*), and the
    volume is created worker-side by _provision_scratch, so the export block is
    the only route from a coordinator's setting to the instance acting on it."""

    def test_it_is_forwarded_when_set(self):
        with mock.patch.dict(os.environ, {"SCW_SCRATCH_SIZE_GB": "250"}):
            cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", None)
        self.assertIn("export SCW_SCRATCH_SIZE_GB='250'", cloud_init)

    def test_it_is_absent_when_unset(self):
        environment = {
            k: v for k, v in os.environ.items() if k != "SCW_SCRATCH_SIZE_GB"
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            cloud_init = cloud_init_queue()._build_cloud_init("pype snippets foo", None)
        self.assertNotIn("SCW_SCRATCH_SIZE_GB", cloud_init)


class TestProvisioningDoesNotBlockTheLoop(unittest.TestCase):
    """Boot, SSH and seeding happen off the main loop.

    They used to run inside _submit_ready_jobs' serial pass, so filling ten
    slots took about fifteen minutes with no polling at all: completions went
    unnoticed, samples were not collected, and finished instances idled at
    full price. The loop now reads a flag the provisioning thread sets.
    """

    def _queue(self):
        queue = ScalewayQueue.__new__(ScalewayQueue)
        queue.log = mock.MagicMock()
        queue._instance_info = {}
        queue._log_streams = {}
        queue._stderr_log_streams = {}
        queue._ssh_key_path = "/tmp/key"
        queue._compute_api = mock.Mock()
        queue._storage_api = mock.Mock()
        return queue

    def _info(self, **over):
        info = {
            "server_id": "srv-1",
            "ip": None,
            "log_path": None,
            "local_log_dir": None,
            "submitted_at": time.time(),
            "seeded": False,
            "seeded_at": None,
            "provision_error": None,
            "abandoned": False,
        }
        info.update(over)
        return info

    def test_an_unseeded_instance_is_pending_not_running(self):
        """Its job script is still blocked on the ready marker."""
        queue = self._queue()
        queue._instance_info["r1"] = self._info()
        self.assertEqual(queue._check_job_status("r1", {})[0], JobStatus.PENDING)

    def test_a_provisioning_error_fails_the_job(self):
        queue = self._queue()
        queue._instance_info["r1"] = self._info(
            provision_error="SSH not reachable on 1.2.3.4 after 180s"
        )
        status, reason = queue._check_job_status("r1", {})
        self.assertEqual(status, JobStatus.FAILED)
        self.assertIn("SSH not reachable", reason)

    def test_an_instance_that_never_provisions_is_failed_not_left_pending(self):
        queue = self._queue()
        queue._instance_info["r1"] = self._info(
            submitted_at=time.time() - (_PROVISION_TIMEOUT_S + 60)
        )
        status, reason = queue._check_job_status("r1", {})
        self.assertEqual(status, JobStatus.FAILED)
        self.assertIn("not provisioned", reason)

    def test_seeding_records_when_it_finished(self):
        """Grace periods must be measured from seeded, not from submitted."""
        queue = self._queue()
        info = self._info()
        queue._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        with mock.patch.object(queue, "_wait_ssh", return_value=True), \
             mock.patch.object(
                 queue, "_wait_cloud_init", return_value=True
             ), \
             mock.patch.object(queue, "_seed_worker_home"), \
             mock.patch.object(queue, "_carbon_cache_mtime", return_value=0.0):
            queue._provision_instance("r1", info)
        self.assertTrue(info["seeded"])
        self.assertIsNotNone(info["seeded_at"])
        self.assertIsNone(info["provision_error"])

    def test_an_unreachable_instance_records_why(self):
        queue = self._queue()
        info = self._info()
        queue._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        with mock.patch.object(queue, "_wait_ssh", return_value=False):
            queue._provision_instance("r1", info)
        self.assertFalse(info["seeded"])
        self.assertIn("SSH not reachable", info["provision_error"])

    def test_an_instance_with_no_ip_records_why(self):
        queue = self._queue()
        info = self._info()
        queue._compute_api.wait_server.return_value = {"public_ip": {}}
        queue._provision_instance("r1", info)
        self.assertIn("no public IP", info["provision_error"])

    def test_an_exception_becomes_a_reported_failure(self):
        """Never silent: the job script would wait on its marker forever."""
        queue = self._queue()
        info = self._info()
        queue._compute_api.wait_server.side_effect = RuntimeError("boom")
        queue._provision_instance("r1", info)
        self.assertIn("boom", info["provision_error"])
        self.assertTrue(queue.log.log.warning.called)

    def test_abandoning_stops_the_thread_before_it_seeds(self):
        """The loop may destroy an instance while provisioning still runs."""
        queue = self._queue()
        info = self._info(abandoned=True)
        queue._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        with mock.patch.object(queue, "_seed_worker_home") as seed:
            queue._provision_instance("r1", info)
        seed.assert_not_called()
        self.assertFalse(info["seeded"])

    def test_a_job_that_never_starts_is_failed_not_run_forever(self):
        """Stuck in a wait loop: SSH answers, no exit code ever appears."""
        queue = self._queue()
        queue._instance_info["r1"] = self._info(
            seeded=True,
            ip="1.2.3.4",
            seeded_at=time.time() - (_JOB_START_GRACE_S + 60),
        )
        with mock.patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            status, reason = queue._check_job_status("r1", {})
        self.assertEqual(status, JobStatus.FAILED)
        self.assertIn("never started", reason)

    def test_a_started_job_without_an_exit_code_is_still_running(self):
        queue = self._queue()
        queue._instance_info["r1"] = self._info(
            seeded=True,
            ip="1.2.3.4",
            seeded_at=time.time() - (_JOB_START_GRACE_S + 60),
            job_started_at=time.time(),
        )
        with mock.patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            status, _ = queue._check_job_status("r1", {})
        self.assertEqual(status, JobStatus.RUNNING)

    def test_seeding_counts_as_proof_ssh_works(self):
        """Otherwise the never-reachable instance is exempt from the timeout."""
        queue = self._queue()
        info = self._info()
        queue._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        with mock.patch.object(queue, "_wait_ssh", return_value=True), \
             mock.patch.object(
                 queue, "_wait_cloud_init", return_value=True
             ), \
             mock.patch.object(queue, "_seed_worker_home"), \
             mock.patch.object(queue, "_carbon_cache_mtime", return_value=0.0):
            queue._provision_instance("r1", info)
        self.assertIsNotNone(info["last_ssh_ok_at"])

    def test_a_cache_written_during_seeding_is_still_pushed(self):
        """The coordinator often fetches the hour's intensity mid-provisioning.

        Stamping carbon_pushed_at from the mtime *after* the rsync marks that
        file as delivered when it was not, and an hour's value is written
        once, so the re-push never fires again: the job runs on the flat
        fallback while the coordinator holds a real measurement.
        """
        queue = self._queue()
        info = self._info()
        queue._compute_api.wait_server.return_value = {
            "public_ip": {"address": "1.2.3.4"}
        }
        mtimes = iter([100.0, 200.0])  # before seeding, then after

        with mock.patch.object(queue, "_wait_ssh", return_value=True), \
             mock.patch.object(
                 queue, "_wait_cloud_init", return_value=True
             ), \
             mock.patch.object(queue, "_seed_worker_home"), \
             mock.patch.object(
                 queue, "_carbon_cache_mtime", side_effect=lambda: next(mtimes)
             ):
            queue._provision_instance("r1", info)

        self.assertEqual(info["carbon_pushed_at"], 100.0)
        # The file written at 200.0 must still look pushable.
        with mock.patch.object(
            queue, "_carbon_cache_mtime", return_value=200.0
        ), mock.patch.object(
            queue, "_push_carbon_cache", return_value=True
        ) as push:
            queue._refresh_carbon_cache(info)
        push.assert_called_once_with("1.2.3.4")
        self.assertEqual(info["carbon_pushed_at"], 200.0)

    def test_finalize_marks_the_instance_abandoned(self):
        queue = self._queue()
        info = self._info(seeded=True, ip="1.2.3.4")
        queue._instance_info["r1"] = info
        queue.handler = mock.Mock()
        queue._finalize_instance("r1", info)
        self.assertTrue(info["abandoned"])


class TestLogsArriveBeforeTheStatusIsWritten(unittest.TestCase):
    """Runtime attaches a job's resource files when it writes a terminal status.

    That is the only moment it looks. Rsyncing them afterwards, as
    _on_job_terminal did, put them on disk seconds too late: every cloud run
    ended with jobs_with_co2: 0 and no per-job resource record, while correct
    resource_consumption.json and resource_samples.json sat in the log dir.
    """

    def _queue(self):
        queue = ScalewayQueue.__new__(ScalewayQueue)
        queue.log = mock.MagicMock()
        queue._instance_info = {
            "r1": {
                "server_id": "srv-1",
                "ip": "1.2.3.4",
                "log_path": "/logs/step",
                "local_log_dir": "/logs/step",
            }
        }
        return queue

    def test_artifacts_are_collected_for_a_finished_job(self):
        queue = self._queue()
        with mock.patch.object(queue, "_rsync_logs") as rsync:
            queue._collect_job_artifacts("r1", {})
        rsync.assert_called_once()
        self.assertTrue(queue._instance_info["r1"]["logs_collected"])

    def test_collection_happens_once_not_twice(self):
        """_on_job_terminal still runs afterwards; it must not re-fetch."""
        queue = self._queue()
        with mock.patch.object(queue, "_rsync_logs") as rsync:
            queue._collect_job_artifacts("r1", {})
            queue._collect_job_artifacts("r1", {})
        rsync.assert_called_once()

    def test_a_job_with_no_instance_is_harmless(self):
        queue = self._queue()
        with mock.patch.object(queue, "_rsync_logs") as rsync:
            queue._collect_job_artifacts("unknown", {})
        rsync.assert_not_called()

    def test_other_queues_do_nothing_here(self):
        """Their jobs already wrote to storage the coordinator shares."""
        self.assertIsNone(
            BaseQueue._collect_job_artifacts(mock.Mock(), "r1", {})
        )


class TestInstancesAreNotLeftRunning(unittest.TestCase):
    """An instance nobody terminates keeps billing.

    A Ctrl+C left eleven of them: instance termination was the last of five
    unguarded shutdown steps, so anything that raised ahead of it — including
    a second Ctrl+C landing in _finalize — skipped it entirely.
    """

    def _queue(self, n=3):
        queue = ScalewayQueue.__new__(ScalewayQueue)
        queue.log = mock.MagicMock()
        queue._compute_api = mock.Mock()
        queue._storage_api = mock.Mock()
        queue._idle_instances = {}
        queue._instance_info = {
            f"r{i}": {"server_id": f"srv-{i}", "ip": f"1.2.3.{i}"}
            for i in range(n)
        }
        return queue

    def test_every_tracked_instance_is_terminated(self):
        queue = self._queue()
        queue._terminate_tracked_instances("test")
        self.assertEqual(queue._compute_api.server_action.call_count, 3)
        self.assertEqual(queue._instance_info, {})

    def test_one_failure_does_not_strand_the_others(self):
        queue = self._queue()
        queue._compute_api.server_action.side_effect = [
            RuntimeError("boom"),
            None,
            None,
        ]
        queue._terminate_tracked_instances("test")
        self.assertEqual(queue._compute_api.server_action.call_count, 3)
        self.assertTrue(queue.log.log.warning.called)

    def test_it_is_idempotent(self):
        """atexit and _cleanup_queue must not fight over the same server."""
        queue = self._queue()
        queue._terminate_tracked_instances("first")
        queue._terminate_instances_atexit()
        self.assertEqual(queue._compute_api.server_action.call_count, 3)

    def test_the_atexit_hook_does_nothing_when_all_is_well(self):
        queue = self._queue(n=0)
        queue._terminate_instances_atexit()
        queue._compute_api.server_action.assert_not_called()

    def test_a_failure_names_the_recovery_command(self):
        queue = self._queue(n=1)
        queue._compute_api.server_action.side_effect = RuntimeError("nope")
        queue._terminate_tracked_instances("test")
        warning = queue.log.log.warning.call_args[0][0]
        self.assertIn("terminate <id>", warning)


class TestProfileCompaction(unittest.TestCase):
    """Merging sub-floor snapshots, without merging away the point of it.

    Scaleway's 1 GB minimum means each small conda env or reference file wastes
    most of a gigabyte. Merging recovers that, but merging everything would
    force a step needing a 4 KB file to provision a volume holding the whole
    profile, so anything already above the floor is left alone.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry_path = Path(self.tmp.name) / "snapshot_registry.json"
        self.admin = QueueAdmin()
        self.log = mock.MagicMock()

    def _registry(self, entries):
        self.registry_path.write_text(json.dumps(entries))

    def _args(self, **over):
        args = mock.Mock(
            max_size_gb=1.0, keep_originals=False, dry_run=True, single=False
        )
        for k, v in over.items():
            setattr(args, k, v)
        return args

    def _run(self, sizes, args=None):
        storage = mock.Mock()
        storage.get_snapshot.side_effect = lambda sid: {
            "id": sid,
            "size": sizes[sid],
        }
        with mock.patch.object(
            self.admin, "_storage_api", return_value=storage
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.PYPE_SNAPSHOT_REGISTRY",
            str(self.registry_path),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._get_instance_id",
            return_value="srv-self",
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.merge_snapshots"
        ) as merge:
            self.admin._compact(args or self._args(), self.log)
        return merge

    def test_single_merges_everything_whatever_the_sizes(self):
        self._registry(
            {
                "p/programs/a": {"snapshot_id": "s1", "in_snapshot_path": "/a"},
                "/ref/big.fa": {"snapshot_id": "big", "in_snapshot_path": "/r"},
            }
        )
        merge = self._run(
            {"s1": 900_000_000, "big": 20_000_000_000},
            self._args(single=True, dry_run=False),
        )
        self.assertEqual(merge.call_args.args[4], ["s1", "big"])
        self.assertEqual(merge.call_args.kwargs["cap_bytes"], 10**13)

    def _messages(self):
        return " ".join(
            str(c[0][0]) for c in self.log.log.info.call_args_list
        )

    def test_small_snapshots_are_selected(self):
        self._registry(
            {
                "p/programs/a": {"snapshot_id": "s1", "in_snapshot_path": "/a"},
                "p/programs/b": {"snapshot_id": "s2", "in_snapshot_path": "/b"},
            }
        )
        self._run({"s1": 900_000_000, "s2": 500_000_000})
        self.assertIn("Merging 2 snapshots", self._messages())

    def test_a_large_snapshot_is_left_alone(self):
        """Merging a 20 GB annotation would penalise every small-file step."""
        self._registry(
            {
                "p/programs/a": {"snapshot_id": "s1", "in_snapshot_path": "/a"},
                "p/programs/b": {"snapshot_id": "s2", "in_snapshot_path": "/b"},
                "/ref/big.fa": {"snapshot_id": "big", "in_snapshot_path": "/r"},
            }
        )
        self._run(
            {
                "s1": 900_000_000,
                "s2": 500_000_000,
                "big": 20_000_000_000,
            }
        )
        messages = self._messages()
        self.assertIn("Leaving big alone", messages)
        self.assertIn("Merging 2 snapshots", messages)

    def test_one_small_snapshot_is_not_worth_merging(self):
        self._registry(
            {
                "p/programs/a": {"snapshot_id": "s1", "in_snapshot_path": "/a"},
                "/ref/big.fa": {"snapshot_id": "big", "in_snapshot_path": "/r"},
            }
        )
        merge = self._run({"s1": 900_000_000, "big": 20_000_000_000})
        merge.assert_not_called()
        self.assertIn("Nothing to gain", self._messages())

    def test_entries_sharing_a_snapshot_are_counted_once(self):
        """A previous compaction, or a multi-file harvest, shares an id."""
        self._registry(
            {
                "p/programs/a": {"snapshot_id": "s1", "in_snapshot_path": "/a"},
                "p/programs/b": {"snapshot_id": "s1", "in_snapshot_path": "/b"},
                "p/programs/c": {"snapshot_id": "s2", "in_snapshot_path": "/c"},
            }
        )
        self._run({"s1": 900_000_000, "s2": 500_000_000})
        self.assertIn("Merging 2 snapshots covering 3 registry", self._messages())

    def test_the_compacted_snapshot_is_named_for_its_profile(self):
        self.assertEqual(
            QueueAdmin._profiles_label(
                {"yolov8m/programs/onnx": {}, "/ref/genome.fa": {}}
            ),
            "yolov8m",
        )

    def test_several_profiles_are_summarised_rather_than_guessed(self):
        label = QueueAdmin._profiles_label(
            {"a/programs/x": {}, "b/programs/y": {}, "c/programs/z": {}}
        )
        self.assertEqual(label, "a-and-2-more")

    def test_reference_only_entries_fall_back(self):
        """Files keyed by path say nothing about which profile built them."""
        self.assertEqual(
            QueueAdmin._profiles_label({"/ref/genome.fa": {}}), "default"
        )

    def test_bins_are_capped_so_a_small_file_restores_a_small_volume(self):
        """One merged volume would make a 30 KB BED file restore 10 GB."""
        gb = 1_000_000_000
        measured = [
            (f"s{i}", f"v{i}", Path(f"/m{i}"), 400_000_000, 100)
            for i in range(6)
        ]
        bins = _pack_bins(measured, gb)
        self.assertGreater(len(bins), 1)
        for members in bins:
            size = _volume_size(
                sum(m[3] for m in members),
                sum(m[4] for m in members),
                buffer=_COMPACT_BUFFER,
            )
            self.assertLessEqual(size, gb)

    def test_sources_merge_instead_of_each_getting_a_volume(self):
        """The real profile: next fit gave four bins for four sources.

        It only ever considered the bin currently open, so a large source
        between two small ones stopped them ever meeting. First fit decreasing
        merges what fits, whichever order they arrived in.
        """
        measured = [
            ("big", "v0", Path("/m0"), 670_000_000, 100),
            ("a", "v1", Path("/m1"), 240_000_000, 100),
            ("mid", "v2", Path("/m2"), 580_000_000, 100),
            ("b", "v3", Path("/m3"), 100_000_000, 100),
        ]
        bins = _pack_bins(measured, 1_000_000_000)
        self.assertLess(len(bins), len(measured))
        self.assertTrue(any(len(members) > 1 for members in bins))

    def test_a_bigger_cap_merges_more(self):
        """Why the default is 2 GB: conda envs are hundreds of MB each."""
        measured = [
            ("big", "v0", Path("/m0"), 670_000_000, 100),
            ("a", "v1", Path("/m1"), 240_000_000, 100),
            ("mid", "v2", Path("/m2"), 580_000_000, 100),
            ("b", "v3", Path("/m3"), 100_000_000, 100),
        ]
        self.assertEqual(
            len(_pack_bins(measured, 2_000_000_000)), 1
        )

    def test_every_source_lands_in_exactly_one_bin(self):
        measured = [
            (f"s{i}", f"v{i}", Path(f"/m{i}"), 300_000_000, 50)
            for i in range(7)
        ]
        bins = _pack_bins(measured, 1_000_000_000)
        placed = [m[0] for members in bins for m in members]
        self.assertEqual(sorted(placed), sorted(m[0] for m in measured))

    def test_a_source_too_big_for_a_bin_gets_its_own(self):
        """Splitting one source across volumes is not possible."""
        measured = [
            ("small", "v1", Path("/m1"), 10_000, 5),
            ("huge", "v2", Path("/m2"), 5_000_000_000, 10),
            ("small2", "v3", Path("/m3"), 10_000, 5),
        ]
        bins = _pack_bins(measured, 1_000_000_000)
        huge_bin = [b for b in bins if any(m[0] == "huge" for m in b)]
        self.assertEqual(len(huge_bin), 1)
        self.assertEqual(len(huge_bin[0]), 1)

    def test_a_generous_cap_reproduces_one_volume(self):
        measured = [
            (f"s{i}", f"v{i}", Path(f"/m{i}"), 400_000_000, 100)
            for i in range(6)
        ]
        bins = _pack_bins(measured, 100_000_000_000)
        self.assertEqual(len(bins), 1)

    def test_the_margin_is_tighter_than_the_general_one(self):
        """At 15% a nominally 1 GB bin held 0.6 GB and nothing ever merged."""
        data = 750_000_000
        self.assertLessEqual(
            _volume_size(data, 1000, buffer=_COMPACT_BUFFER), 1_000_000_000
        )
        self.assertGreater(_volume_size(data, 1000), 1_000_000_000)

    def test_a_lone_source_is_left_alone_rather_than_recopied(self):
        """Re-snapshotting one source costs the same 1 GB floor for no gain."""
        measured = [
            ("only", "v0", Path("/m0"), 900_000_000, 100),
            ("other", "v1", Path("/m1"), 900_000_000, 100),
        ]
        bins = _pack_bins(measured, 1_000_000_000)
        self.assertTrue(all(len(members) == 1 for members in bins))

    def test_dry_run_changes_nothing(self):
        self._registry(
            {
                "p/programs/a": {"snapshot_id": "s1", "in_snapshot_path": "/a"},
                "p/programs/b": {"snapshot_id": "s2", "in_snapshot_path": "/b"},
            }
        )
        merge = self._run({"s1": 900_000_000, "s2": 500_000_000})
        merge.assert_not_called()

    def test_an_empty_registry_is_not_an_error(self):
        self._registry({})
        merge = self._run({})
        merge.assert_not_called()

    def test_an_unreadable_snapshot_is_skipped_loudly(self):
        self._registry(
            {
                "p/programs/a": {"snapshot_id": "s1", "in_snapshot_path": "/a"},
                "p/programs/b": {"snapshot_id": "gone", "in_snapshot_path": "/b"},
                "p/programs/c": {"snapshot_id": "s2", "in_snapshot_path": "/c"},
            }
        )
        storage = mock.Mock()

        def get(sid):
            if sid == "gone":
                raise RuntimeError("404")
            return {"id": sid, "size": 500_000_000}

        storage.get_snapshot.side_effect = get
        with mock.patch.object(
            self.admin, "_storage_api", return_value=storage
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.PYPE_SNAPSHOT_REGISTRY",
            str(self.registry_path),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._get_instance_id",
            return_value="srv-self",
        ), mock.patch("pype.pype_modules.queues.scaleway.merge_snapshots"):
            self.admin._compact(self._args(), self.log)
        self.assertTrue(self.log.log.warning.called)
        self.assertIn("Merging 2 snapshots", self._messages())


class TestRegistryDurability(unittest.TestCase):
    """A lost coordinator must not mean a lost profile.

    The snapshots survive the instance, but nothing maps paths to them without
    the registry, so they become unfindable garbage that still bills and the
    only recovery is a full rebuild.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry_path = Path(self.tmp.name) / "snapshot_registry.json"
        self.admin = QueueAdmin()
        self.log = mock.MagicMock()
        self.storage = mock.Mock()

    def _args(self, **over):
        args = mock.Mock(
            workflow=None,
            profile=None,
            version=None,
            modules_dir=None,
            no_modules=True,
            force=False,
            # argparse always sets this; a bare Mock attribute would be truthy
            # and make the stdout tests meaningless.
            print_modules_path=False,
        )
        for k, v in over.items():
            setattr(args, k, v)
        return args

    def _patches(self):
        return (
            mock.patch.object(
                self.admin, "_storage_api", return_value=self.storage
            ),
            mock.patch(
                "pype.pype_modules.queues.scaleway.PYPE_SNAPSHOT_REGISTRY",
                str(self.registry_path),
            ),
            mock.patch(
                "pype.pype_modules.queues.scaleway._get_instance_id",
                return_value="srv-self",
            ),
        )

    def test_tags_identify_workflow_profile_and_version(self):
        tags = QueueAdmin._registry_tags(
            self._args(workflow="video", profile="yolov8m", version="1.2.3")
        )
        self.assertEqual(
            tags,
            [
                "pype-kind=profile-registry",
                "pype-workflow=video",
                "pype-profile=yolov8m",
                "pype-version=1.2.3",
            ],
        )

    def test_absent_fields_are_simply_omitted(self):
        tags = QueueAdmin._registry_tags(self._args(profile="yolov8m"))
        self.assertEqual(
            tags, ["pype-kind=profile-registry", "pype-profile=yolov8m"]
        )

    def test_the_name_carries_the_identity_too(self):
        """Tags are what commands search on; the name is what a human reads."""
        suffix = QueueAdmin._name_suffix(
            self._args(
                workflow="video_processing",
                profile="yolov8m",
                version="2026.08.07-1",
            ),
            "workflow",
            "profile",
            "version",
        )
        self.assertEqual(suffix, "-video-processing-yolov8m-2026-08-07-1")

    def test_the_name_omits_fields_that_were_not_given(self):
        suffix = QueueAdmin._name_suffix(
            self._args(profile="yolov8m"), "workflow", "profile", "version"
        )
        self.assertEqual(suffix, "-yolov8m")
        self.assertEqual(
            QueueAdmin._name_suffix(self._args(), "workflow", "profile"), ""
        )

    def test_saving_without_a_registry_says_so(self):
        p1, p2, p3 = self._patches()
        with p1, p2, p3, self.assertRaises(PypeError) as ctx:
            self.admin._save_registry(self._args(), self.log)
        self.assertIn("No registry at", str(ctx.exception))

    def test_the_snapshot_is_tagged_at_creation(self):
        """A briefly untagged snapshot could be missed by a tag search."""
        self.registry_path.write_text(json.dumps({"k": {"snapshot_id": "s"}}))
        p1, p2, p3 = self._patches()
        with p1, p2, p3, mock.patch(
            "pype.pype_modules.queues.scaleway._provision_and_mount",
            return_value=("vol-1", "/dev/sdx"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._snapshot_and_detach",
            return_value="snap-new",
        ) as snap, mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copy2"
        ), mock.patch("subprocess.run"):
            self.admin._save_registry(
                self._args(profile="yolov8m"), self.log
            )
        self.assertEqual(
            snap.call_args.kwargs["tags"],
            ["pype-kind=profile-registry", "pype-profile=yolov8m"],
        )

    def test_the_workflow_modules_travel_with_the_registry(self):
        """A registry alone leaves a fresh coordinator with nothing to run.

        The snapshot ids are useless without the built profile YAML and the
        snippets, which live in PYPE_MODULES: pype reports the workflow as not
        installed and finds no pipelines.
        """
        modules = Path(self.tmp.name) / "modules"
        (modules / "profiles").mkdir(parents=True)
        (modules / "profiles" / "yolov8m.yaml").write_text("info: {}\n")
        self.registry_path.write_text(json.dumps({"k": {"snapshot_id": "s"}}))

        copied = []
        p1, p2, p3 = self._patches()
        with p1, p2, p3, mock.patch(
            "pype.pype_modules.queues.scaleway._provision_and_mount",
            return_value=("vol-1", "/dev/sdx"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._snapshot_and_detach",
            return_value="snap-new",
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copytree",
            side_effect=lambda s, d, **k: copied.append((str(s), str(d))),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copy2"
        ), mock.patch(
            "pathlib.Path.write_text"
        ), mock.patch("subprocess.run"):
            self.admin._save_registry(
                self._args(no_modules=False, modules_dir=str(modules)),
                self.log,
            )
        self.assertTrue(
            any(src == str(modules) for src, _dst in copied),
            f"modules were not bundled: {copied}",
        )

    def test_saving_without_modules_warns(self):
        self.registry_path.write_text(json.dumps({"k": {"snapshot_id": "s"}}))
        p1, p2, p3 = self._patches()
        with p1, p2, p3, mock.patch(
            "pype.pype_modules.queues.scaleway._provision_and_mount",
            return_value=("vol-1", "/dev/sdx"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._snapshot_and_detach",
            return_value="snap-new",
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copy2"
        ), mock.patch("pathlib.Path.write_text"), mock.patch(
            "subprocess.run"
        ):
            self.admin._save_registry(self._args(no_modules=True), self.log)
        warning = " ".join(
            str(c[0][0]) for c in self.log.log.warning.call_args_list
        )
        self.assertIn("not installed", warning)

    def test_a_bundle_without_modules_says_what_to_do(self):
        mount = Path(self.tmp.name) / "mount"
        mount.mkdir()
        result = self.admin._restore_modules(mount, self._args(), self.log)
        self.assertIsNone(result)
        warning = " ".join(
            str(c[0][0]) for c in self.log.log.warning.call_args_list
        )
        self.assertIn("pype registry install", warning)

    def test_modules_go_to_the_path_recorded_at_save_time(self):
        """Each job's command carries an absolute PYPE_MODULES."""
        mount = Path(self.tmp.name) / "mount"
        (mount / QueueAdmin._MODULES_IN_SNAPSHOT_NAME).mkdir(parents=True)
        (mount / QueueAdmin._MODULES_IN_SNAPSHOT_NAME / "x.yaml").write_text("")
        recorded = Path(self.tmp.name) / "recorded_modules"
        (mount / QueueAdmin._BUNDLE_MANIFEST_NAME).write_text(
            json.dumps({"modules_path": str(recorded)})
        )
        target = self.admin._restore_modules(mount, self._args(), self.log)
        self.assertEqual(target, recorded)
        self.assertTrue((recorded / "x.yaml").is_file())

    def test_an_existing_modules_dir_is_left_alone_without_force(self):
        mount = Path(self.tmp.name) / "mount"
        (mount / QueueAdmin._MODULES_IN_SNAPSHOT_NAME).mkdir(parents=True)
        existing = Path(self.tmp.name) / "existing"
        existing.mkdir()
        (existing / "keep.me").write_text("mine")
        (mount / QueueAdmin._BUNDLE_MANIFEST_NAME).write_text(
            json.dumps({"modules_path": str(existing)})
        )
        result = self.admin._restore_modules(mount, self._args(), self.log)
        self.assertIsNone(result)
        self.assertTrue((existing / "keep.me").is_file())

    def test_force_replaces_an_existing_modules_dir(self):
        mount = Path(self.tmp.name) / "mount"
        (mount / QueueAdmin._MODULES_IN_SNAPSHOT_NAME).mkdir(parents=True)
        (mount / QueueAdmin._MODULES_IN_SNAPSHOT_NAME / "new.yaml").write_text("")
        existing = Path(self.tmp.name) / "existing"
        existing.mkdir()
        (existing / "old.yaml").write_text("stale")
        (mount / QueueAdmin._BUNDLE_MANIFEST_NAME).write_text(
            json.dumps({"modules_path": str(existing)})
        )
        self.admin._restore_modules(mount, self._args(force=True), self.log)
        self.assertTrue((existing / "new.yaml").is_file())
        self.assertFalse((existing / "old.yaml").exists())

    def _set(self, modules="/opt/wf", config=None, env=None, **over):
        """Point PYPE_MODULES at *modules*, with a given config file and env."""
        self.config_path = Path(self.tmp.name) / "config"
        if config is not None:
            self.config_path.write_text(config)
        environment = {"PYPE_MODULES": env} if env else {}
        with mock.patch(
            "pype.pype_modules.queues.scaleway.pype_config", str(self.config_path)
        ), mock.patch.dict(os.environ, environment, clear=not env):
            self.admin._set_modules_path(
                Path(modules), self._args(**over), self.log
            )
        said = " ".join(
            str(c[0][0])
            for c in self.log.log.info.call_args_list
            + self.log.log.warning.call_args_list
        )
        return said

    def written(self):
        return load_config(str(self.config_path))

    def test_the_config_file_is_written(self):
        """One line there holds for every shell and every job, where an export
        has to be repeated in each new session."""
        self._set()
        self.assertEqual(self.written()["PYPE_MODULES"], "/opt/wf")

    def test_a_config_file_that_did_not_exist_is_created(self):
        self._set(config=None)
        self.assertEqual(self.written()["PYPE_MODULES"], "/opt/wf")

    def test_an_existing_path_is_replaced_and_the_old_one_named(self):
        said = self._set(config="PYPE_MODULES=/somewhere/else\n")
        self.assertEqual(self.written()["PYPE_MODULES"], "/opt/wf")
        self.assertIn("/somewhere/else", said)

    def test_everything_else_in_the_file_survives(self):
        """It is hand-edited, and holds the API token and carbon settings."""
        self._set(
            config=(
                "# my coordinator\n"
                "COMPUTE_BIO_TOKEN=secret\n"
                "PYPE_MODULES=/old\n"
                "PYPE_CARBON_COUNTRY=FR\n"
            )
        )
        config = self.written()
        self.assertEqual(config["COMPUTE_BIO_TOKEN"], "secret")
        self.assertEqual(config["PYPE_CARBON_COUNTRY"], "FR")
        self.assertEqual(config["PYPE_MODULES"], "/opt/wf")
        self.assertIn("# my coordinator", self.config_path.read_text())

    def test_a_commented_out_setting_is_not_mistaken_for_one(self):
        self._set(config="#PYPE_MODULES=/disabled\n")
        text = self.config_path.read_text()
        self.assertIn("#PYPE_MODULES=/disabled", text)
        self.assertEqual(self.written()["PYPE_MODULES"], "/opt/wf")

    def test_the_write_is_atomic(self):
        """This file decides where every pype command looks for its modules,
        and it carries the operator's token."""
        self._set(config="PYPE_MODULES=/old\n")
        leftovers = [
            p.name for p in Path(self.tmp.name).iterdir() if ".tmp." in p.name
        ]
        self.assertEqual(leftovers, [])

    def test_an_exported_variable_that_disagrees_is_a_warning(self):
        """The one case where writing the file changes nothing: the environment
        wins, so this shell would still use the old tree."""
        said = self._set(env="/exported/elsewhere")
        self.assertIn("/exported/elsewhere", said)
        self.assertTrue(self.log.log.warning.called)

    def test_an_agreeing_environment_is_not_complained_about(self):
        self._set(modules="/opt/wf", env="/opt/wf")
        self.log.log.warning.assert_not_called()

    def test_nothing_reaches_stdout_unless_asked(self):
        """Log lines go to stderr, so stdout can carry the path alone."""
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self._set()
        self.assertEqual(out.getvalue(), "")

    def test_the_flag_prints_the_path_and_only_the_path(self):
        """For PYPE_MODULES=$(pype queues scaleway restore-registry ...)."""
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self._set(print_modules_path=True)
        self.assertEqual(out.getvalue().strip(), "/opt/wf")

    def _check(self, entries, existing_ids):
        self.registry_path.write_text(json.dumps(entries))
        self.storage.list_snapshots.return_value = [
            {"id": i} for i in existing_ids
        ]
        args = self._args()
        args.registry = str(self.registry_path)
        with mock.patch.object(
            self.admin, "_storage_api", return_value=self.storage
        ):
            self.admin._check_registry(args, self.log)

    def test_a_coherent_registry_passes_quietly(self):
        self._check(
            {"p/programs/a": {"snapshot_id": "s1"}}, ["s1", "unrelated"]
        )
        self.log.log.warning.assert_not_called()

    def test_a_missing_program_is_fatal(self):
        """No job can succeed without its programs."""
        with self.assertRaises(SystemExit) as ctx:
            self._check({"p/programs/a": {"snapshot_id": "gone"}}, ["other"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(self.log.log.error.called)

    def test_a_missing_output_is_reported_but_not_fatal(self):
        """Outputs accumulate from earlier runs; this pipeline may not need them."""
        self._check(
            {
                "p/programs/a": {"snapshot_id": "s1"},
                "/data/old_run.bam": {"snapshot_id": "gone"},
            },
            ["s1"],
        )
        warning = " ".join(
            str(c[0][0]) for c in self.log.log.warning.call_args_list
        )
        self.assertIn("missing output", warning)
        self.log.log.error.assert_not_called()

    def test_it_names_every_entry_sharing_a_dead_snapshot(self):
        with self.assertRaises(SystemExit):
            self._check(
                {
                    "p/programs/a": {"snapshot_id": "gone"},
                    "p/programs/b": {"snapshot_id": "gone"},
                },
                [],
            )
        warning = " ".join(
            str(c[0][0]) for c in self.log.log.warning.call_args_list
        )
        self.assertIn("p/programs/a", warning)
        self.assertIn("p/programs/b", warning)

    def test_an_empty_registry_is_not_an_error(self):
        self._check({}, [])
        self.log.log.warning.assert_not_called()

    def test_restoring_with_no_match_names_the_tags(self):
        self.storage.list_snapshots.return_value = []
        p1, p2, p3 = self._patches()
        with p1, p2, p3, self.assertRaises(PypeError) as ctx:
            self.admin._restore_registry(
                self._args(profile="yolov8m"), self.log
            )
        self.assertIn("pype-profile=yolov8m", str(ctx.exception))

    def test_restoring_prefers_the_newest_match(self):
        self.storage.list_snapshots.return_value = [
            {"id": "old", "created_at": "2026-01-01T00:00:00Z"},
            {"id": "new", "created_at": "2026-08-01T00:00:00Z"},
        ]
        p1, p2, p3 = self._patches()
        with p1, p2, p3, mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            return_value=("vol-1", "/dev/sdx"),
        ) as restore, mock.patch(
            "pype.pype_modules.queues.scaleway._discard_mounted_volume"
        ), mock.patch.object(
            Path, "is_file", return_value=True
        ), mock.patch.object(
            Path, "read_text", return_value="{}"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copy2"
        ):
            self.admin._restore_registry(self._args(), self.log)
        self.assertEqual(restore.call_args[0][2], "new")

    def test_an_existing_registry_is_backed_up_not_clobbered(self):
        """Whatever it names is the only handle on those snapshots."""
        self.registry_path.write_text(json.dumps({"existing": {}}))
        self.storage.list_snapshots.return_value = [
            {"id": "snap", "created_at": "2026-08-01T00:00:00Z"}
        ]
        copies = []
        p1, p2, p3 = self._patches()
        with p1, p2, p3, mock.patch(
            "pype.pype_modules.queues.scaleway._restore_and_mount",
            return_value=("vol-1", "/dev/sdx"),
        ), mock.patch(
            "pype.pype_modules.queues.scaleway._discard_mounted_volume"
        ), mock.patch(
            "pype.pype_modules.queues.scaleway.shutil.copy2",
            side_effect=lambda a, b: copies.append((str(a), str(b))),
        ), mock.patch.object(
            Path, "is_file", return_value=True
        ), mock.patch.object(
            Path, "read_text", return_value="{}"
        ):
            self.admin._restore_registry(self._args(), self.log)
        self.assertTrue(any(".bak" in dest for _src, dest in copies))
        self.assertTrue(self.log.log.warning.called)


class TestResourceCleanupCli(unittest.TestCase):
    """Listing is read-only; destruction takes ids the operator typed.

    The previous `orphans` command tried to work out which instances a live
    coordinator claimed. That only works on the coordinator, cannot see runs on
    another host, and fell back to instance age, which is meaningless when a
    genomics step legitimately runs for 24 hours.
    """

    def setUp(self):
        self.admin = QueueAdmin()
        self.log = mock.MagicMock()

    def _messages(self):
        return " ".join(
            str(c[0][0]) for c in self.log.log.info.call_args_list
        )

    def test_listing_instances_terminates_nothing(self):
        api = mock.Mock()
        api.list_servers.return_value = [
            {
                "id": "srv-1",
                "name": "pype-wkr-a",
                "state": "running",
                "commercial_type": "DEV1-S",
                "creation_date": "2026-08-08T00:00:00Z",
            }
        ]
        self.admin._list_instances(
            api, mock.Mock(all=False), self.log
        )
        api.server_action.assert_not_called()
        self.assertIn("srv-1", self._messages())

    def test_listing_warns_that_some_may_be_live(self):
        api = mock.Mock()
        api.list_servers.return_value = [
            {"id": "srv-1", "name": "pype-wkr-a", "creation_date": None}
        ]
        self.admin._list_instances(api, mock.Mock(all=False), self.log)
        self.assertIn("running pipeline", self._messages())

    def test_terminate_deletes_exactly_the_ids_given(self):
        api = mock.Mock()
        args = mock.Mock(ids=["srv-1", "srv-2"], older_than_hours=None)
        self.admin._terminate(api, args, self.log)
        self.assertEqual(
            [c[0][0] for c in api.server_action.call_args_list],
            ["srv-1", "srv-2"],
        )
        api.list_servers.assert_not_called()

    def test_terminate_with_no_ids_does_nothing(self):
        api = mock.Mock()
        args = mock.Mock(ids=[], older_than_hours=None)
        self.admin._terminate(api, args, self.log)
        api.server_action.assert_not_called()

    def test_older_than_selects_by_age_and_keeps_explicit_ids(self):
        api = mock.Mock()
        now = _dt.datetime.now(_dt.timezone.utc)
        api.list_servers.return_value = [
            {
                "id": "srv-old",
                "creation_date": (now - _dt.timedelta(hours=30)).isoformat(),
            },
            {
                "id": "srv-young",
                "creation_date": (now - _dt.timedelta(hours=1)).isoformat(),
            },
        ]
        args = mock.Mock(ids=["srv-named"], older_than_hours=26)
        self.admin._terminate(api, args, self.log)
        terminated = [c[0][0] for c in api.server_action.call_args_list]
        self.assertIn("srv-named", terminated)
        self.assertIn("srv-old", terminated)
        self.assertNotIn("srv-young", terminated)

    def test_one_failure_does_not_stop_the_rest(self):
        """An attached volume refuses while its instance shuts down."""
        delete = mock.Mock(side_effect=[RuntimeError("in use"), None, None])
        QueueAdmin._delete_resources(
            ["a", "b", "c"], delete, "volume", self.log
        )
        self.assertEqual(delete.call_count, 3)
        self.assertTrue(self.log.log.warning.called)

    def test_age_is_rendered_for_humans(self):
        now = _dt.datetime.now(_dt.timezone.utc)
        self.assertTrue(
            QueueAdmin._age((now - _dt.timedelta(hours=3)).isoformat())
            .endswith("h")
        )
        self.assertTrue(
            QueueAdmin._age((now - _dt.timedelta(days=5)).isoformat())
            .endswith("d")
        )
        self.assertEqual(QueueAdmin._age(None), "?")
        self.assertEqual(QueueAdmin._age("not a date"), "?")


class TestARunningJobsLogsAreReachable(unittest.TestCase):
    """A cloud job's log exists only on its instance until the job ends.

    The coordinator's copy arrives with _rsync_logs at termination, so without
    fetching on demand a running job is uninspectable for its whole life —
    exactly when somebody wants to look at it.
    """

    def _handler(self, info=None, key="/tmp/key"):
        handler = ScalewayCommandHandler(mock.Mock(), 10, log=mock.MagicMock())
        handler.attach_instances(lambda _rid: info, lambda: key)
        return handler

    def test_it_reads_the_log_off_the_instance(self):
        handler = self._handler({"ip": "1.2.3.4"})
        with mock.patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                [], 0, "Traceback...\nImportError: libGL.so.1\n", ""
            )
            out = handler._fetch_remote_logs(
                "r1", {}, "/home/ubuntu/logs/run/step/stderr", 100
            )
        self.assertIn("libGL", out)
        argv = run.call_args[0][0]
        self.assertIn("ubuntu@1.2.3.4", argv)
        self.assertIn("tail -n 100 /home/ubuntu/logs/run/step/stderr", argv[-1])

    def test_it_asks_for_the_whole_file_when_no_limit_is_given(self):
        handler = self._handler({"ip": "1.2.3.4"})
        with mock.patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "x", "")
            handler._fetch_remote_logs("r1", {}, "/logs/stderr", None)
        self.assertIn("cat /logs/stderr", run.call_args[0][0][-1])

    def test_a_job_with_no_instance_yields_nothing(self):
        """Already finished, or not yet provisioned."""
        handler = self._handler(None)
        self.assertIsNone(
            handler._fetch_remote_logs("r1", {}, "/logs/stderr", 10)
        )

    def test_an_unreachable_instance_is_reported_not_swallowed(self):
        handler = self._handler({"ip": "1.2.3.4"})
        with mock.patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                [], 255, "", "Connection refused"
            )
            out = handler._fetch_remote_logs("r1", {}, "/logs/stderr", 10)
        self.assertIsNone(out)
        self.assertTrue(handler.log.log.warning.called)

    def test_other_queues_are_unaffected(self):
        """A scheduler writes to shared storage; the local file is the live view."""

        class PlainHandler(QueueCommandHandler):
            def submit_job(self, *a, **k):
                raise NotImplementedError

            def check_job_status(self, *a, **k):
                raise NotImplementedError

            def get_queue_load(self, *a, **k):
                raise NotImplementedError

            def _cancel_job_impl(self, *a, **k):
                raise NotImplementedError

        self.assertIsNone(
            PlainHandler()._fetch_remote_logs("r1", {}, "/logs/stderr", 10)
        )


if __name__ == "__main__":
    unittest.main()
