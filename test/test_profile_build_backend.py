"""A profile build reads its own results through the storage backend.

Under a cloud backend a reference file built during `pype profiles build`
lives in a snapshot and never lands on local disk, and the registry that
records it is written by a *different* StorageBackend instance than the one
the build holds. Both of those broke the build in ways that looked like the
build had not run: "missing result files" for a file that had just been
harvested, and "File ERROR" from a profile check that stat'ed the filesystem.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pype.pype_modules.queues.scaleway import SnapshotRegistry
from pype.utils.overlay import (
    _BUILD_CONTEXT,
    get_build_context,
    set_build_context,
)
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


if __name__ == "__main__":
    unittest.main()
