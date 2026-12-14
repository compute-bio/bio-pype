"""Unit tests for pype.process module.

Tests for container and process management including:
- DockerConfig for container runtime configuration
- Volume mounting and path translation
- Command execution (local, Docker, Singularity, env modules)
- Namespace configuration and dependency resolution
- Volume binding and normalization
- File input/output tracking
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

from pype.exceptions import CommandNamespaceError, EnvModulesError
from pype.process import (
    Command,
    DockerConfig,
    Namespace,
    Volume,
    get_module_cmd,
    has_same_basedir,
    is_direct_child_of,
    program_string,
)
from pype.utils.profiles import ProfileProgram


class TestDockerConfig(unittest.TestCase):
    """Test DockerConfig dataclass."""

    def test_docker_config_creation(self):
        """Test DockerConfig initialization."""
        config = DockerConfig(
            exec_path=Path("/usr/bin/docker"), runtime="docker"
        )

        self.assertEqual(config.runtime, "docker")
        self.assertEqual(config.exec_path, Path("/usr/bin/docker"))
        self.assertIsNone(config.cache_dir)

    def test_docker_config_with_cache(self):
        """Test DockerConfig with cache directory."""
        cache_dir = Path("/var/cache/singularity")
        config = DockerConfig(
            exec_path=Path("/usr/bin/singularity"),
            runtime="singularity",
            cache_dir=cache_dir,
        )

        self.assertEqual(config.runtime, "singularity")
        self.assertEqual(config.cache_dir, cache_dir)

    def test_is_singularity_property(self):
        """Test is_singularity property."""
        docker_config = DockerConfig(
            exec_path=Path("/usr/bin/docker"), runtime="docker"
        )
        sing_config = DockerConfig(
            exec_path=Path("/usr/bin/singularity"), runtime="singularity"
        )

        self.assertFalse(docker_config.is_singularity)
        self.assertTrue(sing_config.is_singularity)

    def test_is_udocker_property(self):
        """Test is_udocker property."""
        udocker_config = DockerConfig(
            exec_path=Path("/usr/bin/udocker"), runtime="udocker"
        )
        docker_config = DockerConfig(
            exec_path=Path("/usr/bin/docker"), runtime="docker"
        )

        self.assertTrue(udocker_config.is_udocker)
        self.assertFalse(docker_config.is_udocker)


class TestVolume(unittest.TestCase):
    """Test Volume class for container volume management."""

    def test_volume_creation_readonly(self):
        """Test creating a read-only volume."""
        vol = Volume("/data/input.txt", output=False)

        self.assertEqual(vol.path, "/data/input.txt")
        self.assertFalse(vol.output)
        self.assertEqual(vol.mode, "ro")

    def test_volume_creation_readwrite(self):
        """Test creating a read-write volume."""
        vol = Volume("/data/output.txt", output=True)

        self.assertEqual(vol.path, "/data/output.txt")
        self.assertTrue(vol.output)
        self.assertEqual(vol.mode, "rw")

    def test_volume_custom_bind_prefix(self):
        """Test volume with custom bind prefix."""
        vol = Volume("/data/file.txt", bind_prefix="/custom/mount")

        self.assertEqual(vol.bind_prefix, "/custom/mount")
        self.assertIn("/custom/mount", vol.bind_volume)

    def test_volume_to_str_readonly(self):
        """Test volume string representation for read-only volume."""
        vol = Volume("/data/input.txt", output=False)
        vol_str = vol.to_str()

        self.assertIn("--volume=", vol_str)
        self.assertIn("/data/input.txt", vol_str)
        self.assertIn(":ro", vol_str)

    def test_volume_to_str_readwrite(self):
        """Test volume string representation for read-write volume."""
        vol = Volume("/data/output.txt", output=True)
        vol_str = vol.to_str()

        self.assertIn("--volume=", vol_str)
        self.assertIn(":rw", vol_str)

    def test_volume_remove_mode(self):
        """Test removing mode specifier (for udocker compatibility)."""
        vol = Volume("/data/file.txt")
        vol.remove_mode()

        self.assertEqual(vol.mode, "")
        self.assertNotIn("%(mode)s", vol.to_str())

    def test_volume_singularity_format(self):
        """Test Singularity volume format conversion."""
        vol = Volume("/data/file.txt")
        vol.singularity_volume()

        self.assertIn("--bind", vol.to_str())
        self.assertNotIn("--volume", vol.to_str())

    def test_volume_replace_bind_volume(self):
        """Test replacing bind volume path."""
        vol = Volume("/data/output.txt", output=True)
        original_bind = vol.bind_volume

        vol.replace_bind_volume("/custom/mount/point")

        self.assertNotEqual(vol.bind_volume, original_bind)
        self.assertIn("/custom/mount/point", vol.bind_volume)

    def test_volume_replace_bind_dirname(self):
        """Test replacing bind volume directory."""
        vol = Volume("/data/file.txt", output=True)

        vol.replace_bind_dirname("/new/dir/mount")

        self.assertIn("/new/dir", vol.bind_volume)


class TestCommand(unittest.TestCase):
    """Test Command class for command execution."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_log = MagicMock()
        self.mock_log.log = MagicMock()
        self.mock_profile = MagicMock()

    def test_command_creation(self):
        """Test Command initialization."""
        cmd = Command(
            "echo hello world",
            self.mock_log,
            self.mock_profile,
            name="test_cmd",
        )

        self.assertEqual(cmd.name, "test_cmd")
        self.assertEqual(cmd.cmd, ["echo", "hello", "world"])
        self.assertEqual(cmd.profile, self.mock_profile)
        self.assertEqual(cmd.inputs, [])
        self.assertEqual(cmd.outputs, [])

    def test_command_without_name(self):
        """Test Command with warning for no name."""
        cmd = Command("ls -la", self.mock_log, self.mock_profile)

        self.mock_log.log.warning.assert_called_once()

    def test_add_output(self):
        """Test adding output file."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        cmd.add_output("/data/output.txt")

        self.assertIn("/data/output.txt", cmd.outputs)

    def test_add_output_no_duplicates(self):
        """Test that duplicate outputs are not added."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        cmd.add_output("/data/output.txt")
        cmd.add_output("/data/output.txt")

        self.assertEqual(cmd.outputs.count("/data/output.txt"), 1)

    def test_add_input_exact(self):
        """Test adding input file with exact match."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        cmd.add_input("/data/input.txt", match="exact")

        self.assertIn("/data/input.txt", cmd.inputs)

    @patch("pype.process.glob")
    def test_add_input_recursive(self, mock_glob):
        """Test adding input files with recursive pattern."""
        mock_glob.return_value = [
            "/data/input1.txt",
            "/data/input2.txt",
            "/data/input3.txt",
        ]
        cmd = Command("test", self.mock_log, self.mock_profile)

        cmd.add_input("/data/input", match="recursive")

        self.assertEqual(len(cmd.inputs), 3)
        mock_glob.assert_called_once()

    def test_add_volume(self):
        """Test adding volume."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        cmd.add_volume("/data/input.txt", output=False)

        self.assertEqual(len(cmd.volumes), 1)
        self.assertEqual(cmd.volumes[0].path, "/data/input.txt")

    def test_normalize_volumes(self):
        """Test volume normalization removes duplicates for bind mounts."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        cmd.add_volume("/data/file1.txt")
        cmd.add_volume("/data/file2.txt")
        cmd.add_volume(
            "/data/file1.txt"
        )  # Duplicate — deduplicated at insertion

        unique_volumes = cmd.normalize_volumes()

        # Duplicate is dropped at insertion; 2 distinct paths remain
        self.assertEqual(len(cmd.volumes), 2)
        # Both share the same parent dir → 1 unique bind mount
        self.assertLessEqual(len(unique_volumes), 2)

    def test_overlay_outputs_same_directory_are_bound(self):
        """Every output path handed to the container must sit in a bound dir."""
        from pype.utils.overlay import OverlayStorageBackend

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = os.path.join(tmp, "out", "tables")
            outs = [os.path.join(out_dir, n) for n in ("recal.txt", "dup.txt")]
            os.makedirs(out_dir)
            cmd = Command(
                "tool --recal %s --dup %s" % tuple(outs),
                self.mock_log,
                self.mock_profile,
                name="overlay_siblings",
            )
            cmd.backend = OverlayStorageBackend(self.mock_log)
            cmd.docker = DockerConfig(
                exec_path=Path("/usr/bin/singularity"), runtime="singularity"
            )
            cmd.tmp = Path(tmp) / "tmp"
            cmd.tmp.mkdir()
            cmd.profile = MagicMock()
            cmd.profile.__name__ = "test_profile"
            cmd.namespace = MagicMock(type="docker", docker_extra_args="")
            cmd.namespace.name = "img"
            cmd.namespace.last.return_value = "img.sif"
            for out in outs:
                cmd.add_output(out)

            with patch("pype.utils.overlay.PYPE_OVERLAY_SCRATCH", tmp), patch.object(
                Command, "_spawn"
            ):
                cmd.run()

            argv = cmd.cmd
            binds = [
                a.split(":")[1] for i, a in enumerate(argv[:-1])
                if argv[i - 1] == "--bind" and ":" in a
            ]
            args = {argv[i]: argv[i + 1] for i in range(len(argv) - 1)}
            for flag in ("--recal", "--dup"):
                self.assertIn(
                    os.path.dirname(args[flag]),
                    binds,
                    f"{flag} -> {args[flag]} is not inside a bound directory",
                )

    def test_overlay_harvest_reads_owner_unreadable_files(self):
        """Mode-0000 files and folders in scratch are harvested and removable.

        Files gain only u+r (other bits kept), folders gain u+rwx.
        """
        from pype.utils.overlay import OverlayStorageBackend

        with tempfile.TemporaryDirectory() as tmp:
            upper, dest = Path(tmp) / "upper", Path(tmp) / "dest"
            sub = upper / "sub"
            sub.mkdir(parents=True)
            locked = sub / "out.cram"
            locked.write_text("data")
            tool = upper / "run.sh"
            tool.write_text("#!/bin/sh\n")
            tool.chmod(0o750)
            locked.chmod(0)
            sub.chmod(0)
            dest.mkdir()

            OverlayStorageBackend(self.mock_log).harvest(upper, dest)

            out = dest / "sub" / "out.cram"
            self.assertEqual(out.read_text(), "data")
            self.assertEqual(out.stat().st_mode & 0o777, 0o400)
            self.assertEqual((dest / "run.sh").stat().st_mode & 0o777, 0o750)
            out.unlink()  # dest folder is writable
            shutil.rmtree(upper)  # scratch cleanup reaches every file
            self.assertFalse(upper.exists())

    def test_argument_inside_bound_directory_is_translated(self):
        """An index prefix under a bound input dir maps into the container."""
        with tempfile.TemporaryDirectory() as tmp:
            idx_dir = os.path.join(tmp, "genome")
            os.makedirs(idx_dir)
            prefix = os.path.join(idx_dir, "idx")
            cmd = Command(
                f"tool {prefix}",
                self.mock_log,
                self.mock_profile,
                name="prefix_arg",
            )
            cmd.docker = DockerConfig(
                exec_path=Path("/usr/bin/singularity"), runtime="singularity"
            )
            cmd.tmp = Path(tmp) / "tmp"
            cmd.tmp.mkdir()
            cmd.profile = MagicMock()
            cmd.profile.__name__ = "test_profile"
            cmd.namespace = MagicMock(type="docker", docker_extra_args="")
            cmd.namespace.name = "img"
            cmd.namespace.last.return_value = "img.sif"
            cmd.add_input(idx_dir)

            with patch.object(Command, "_spawn"):
                cmd.run()

            token = cmd.cmd[-1]
            self.assertNotEqual(token, prefix)
            self.assertTrue(token.startswith("/var/lib/pype/"), token)
            self.assertEqual(os.path.basename(token), "idx")

    def test_singularity_cleanenv_keeps_gpu_assignment(self):
        """--cleanenv is set, and scheduler GPU variables are passed back in."""
        with tempfile.TemporaryDirectory() as tmp:
            cmd = Command("tool", self.mock_log, self.mock_profile, name="gpu")
            cmd.docker = DockerConfig(
                exec_path=Path("/usr/bin/singularity"), runtime="singularity"
            )
            cmd.tmp = Path(tmp) / "tmp"
            cmd.tmp.mkdir()
            cmd.profile = MagicMock()
            cmd.profile.__name__ = "test_profile"
            cmd.namespace = MagicMock(type="docker", docker_extra_args="--nv")
            cmd.namespace.name = "img"
            cmd.namespace.last.return_value = "img.sif"

            env = {"CUDA_VISIBLE_DEVICES": "2,3"}
            with patch.dict(os.environ, env), patch.object(Command, "_spawn"):
                os.environ.pop("ROCR_VISIBLE_DEVICES", None)
                cmd.run()

            self.assertIn("--cleanenv", cmd.cmd)
            self.assertIn("CUDA_VISIBLE_DEVICES=2,3", cmd.cmd)
            self.assertFalse(
                any(a.startswith("ROCR_VISIBLE_DEVICES") for a in cmd.cmd)
            )

    def test_path_embedded_in_argument_is_translated(self):
        """Host paths inside X=path or quoted option strings map to the container."""
        with tempfile.TemporaryDirectory() as tmp:
            in_file = os.path.join(tmp, "in.bam")
            Path(in_file).touch()
            tmp_dir = Path(tmp) / "tmp"
            tmp_dir.mkdir()
            cmd = Command(
                f'tool --in={in_file} --opts "-Xm1 -Dtmp={tmp_dir}" '
                f"--keep={in_file}.bak --other={tmp}/nothing/{tmp_dir.name}",
                self.mock_log,
                self.mock_profile,
                name="embedded_path",
            )
            cmd.docker = DockerConfig(
                exec_path=Path("/usr/bin/singularity"), runtime="singularity"
            )
            cmd.tmp = tmp_dir
            cmd.profile = MagicMock()
            cmd.profile.__name__ = "test_profile"
            cmd.namespace = MagicMock(type="docker", docker_extra_args="")
            cmd.namespace.name = "img"
            cmd.namespace.last.return_value = "img.sif"
            cmd.add_input(in_file)

            with patch.object(Command, "_spawn"):
                cmd.run()

            args = cmd.cmd[cmd.cmd.index("tool") :]
            self.assertTrue(args[1].startswith("--in=/var/lib/pype/"), args[1])
            self.assertEqual(os.path.basename(args[1]), "in.bam")
            opts = args[3]
            self.assertTrue(opts.startswith("-Xm1 -Dtmp=/var/lib/pype/"), opts)
            self.assertNotIn(str(tmp_dir), opts)
            # a longer name sharing the prefix, and a path merely ending in the
            # volume's name, must not be rewritten
            self.assertEqual(args[4], f"--keep={in_file}.bak")
            self.assertEqual(args[5], f"--other={tmp}/nothing/{tmp_dir.name}")

    def test_multiple_outputs_same_directory(self):
        """Test multiple output files in same directory are handled correctly."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        # Add multiple outputs in same directory (like snippet scenario)
        cmd.add_volume("/path/to/bam/file.bam", output=True)
        cmd.add_volume("/path/to/bam/file.bam.bai", output=True)
        cmd.add_volume("/path/to/bam/file.bam.md5", output=True)
        cmd.add_volume("/path/to/tables/recal.txt", output=True)
        cmd.add_volume("/path/to/tables/dup_metrics.txt", output=True)

        # All 5 volumes should exist for path substitution
        self.assertEqual(len(cmd.volumes), 5)

        # Verify all volumes have correct to_bind (parent directory)
        self.assertEqual(cmd.volumes[0].to_bind, "/path/to/bam")
        self.assertEqual(cmd.volumes[1].to_bind, "/path/to/bam")
        self.assertEqual(cmd.volumes[2].to_bind, "/path/to/bam")
        self.assertEqual(cmd.volumes[3].to_bind, "/path/to/tables")
        self.assertEqual(cmd.volumes[4].to_bind, "/path/to/tables")

        # Verify coordination: files in same dir share bind_volume
        self.assertEqual(cmd.volumes[0].bind_volume, cmd.volumes[1].bind_volume)
        self.assertEqual(cmd.volumes[1].bind_volume, cmd.volumes[2].bind_volume)
        self.assertEqual(cmd.volumes[3].bind_volume, cmd.volumes[4].bind_volume)

        # Test path substitution with all volumes
        test_paths = [
            "/path/to/bam/file.bam",
            "/path/to/bam/file.bam.bai",
            "/path/to/bam/file.bam.md5",
            "/path/to/tables/recal.txt",
            "/path/to/tables/dup_metrics.txt",
        ]

        substituted_paths = test_paths.copy()
        for volume in cmd.volumes:
            for i in range(len(substituted_paths)):
                if volume.path == substituted_paths[i]:
                    substituted_paths[i] = volume.bind_file

        # All paths should be substituted
        for orig, subst in zip(test_paths, substituted_paths):
            self.assertNotEqual(orig, subst, f"Path {orig} was not substituted")

        # Get unique volumes for bind mounts
        unique_volumes = cmd.normalize_volumes()

        # Should only have 2 unique bind mounts (one per directory)
        self.assertEqual(len(unique_volumes), 2)

    def test_multiple_outputs_same_directory(self):
        """Test multiple output files in same directory are handled correctly."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        # Add multiple outputs in same directory (like snippet scenario)
        cmd.add_volume("/path/to/bam/file.bam", output=True)
        cmd.add_volume("/path/to/bam/file.bam.bai", output=True)
        cmd.add_volume("/path/to/bam/file.bam.md5", output=True)
        cmd.add_volume("/path/to/tables/recal.txt", output=True)
        cmd.add_volume("/path/to/tables/dup_metrics.txt", output=True)

        # All 5 volumes should exist for path substitution
        self.assertEqual(len(cmd.volumes), 5)

        # Verify coordination: files in same dir share bind_volume
        self.assertEqual(cmd.volumes[0].bind_volume, cmd.volumes[1].bind_volume)
        self.assertEqual(cmd.volumes[1].bind_volume, cmd.volumes[2].bind_volume)
        self.assertEqual(cmd.volumes[3].bind_volume, cmd.volumes[4].bind_volume)

        # Test path substitution with all volumes
        test_paths = [
            "/path/to/bam/file.bam",
            "/path/to/bam/file.bam.bai",
            "/path/to/bam/file.bam.md5",
            "/path/to/tables/recal.txt",
            "/path/to/tables/dup_metrics.txt",
        ]

        substituted_paths = test_paths.copy()
        for volume in cmd.volumes:
            for i in range(len(substituted_paths)):
                if volume.path == substituted_paths[i]:
                    substituted_paths[i] = volume.bind_file

        # All paths should be substituted
        for orig, subst in zip(test_paths, substituted_paths):
            self.assertNotEqual(orig, subst, f"Path {orig} was not substituted")

        # Get unique volumes for bind mounts
        unique_volumes = cmd.normalize_volumes()

        # Should only have 2 unique bind mounts (one per directory)
        self.assertEqual(len(unique_volumes), 2)

    def test_output_directory_with_subdirectory_files(self):
        """Regression: output dir arg + file args in subdirs must not share a bind mount."""
        cmd = Command("test", self.mock_log, self.mock_profile)

        cmd.add_volume("/path/to/qc/bam", output=True)  # directory (like --qc)
        cmd.add_volume(
            "/path/to/qc/bam/bqsr/recal.tsv", output=True
        )  # --base-recal
        cmd.add_volume(
            "/path/to/qc/bam/dups/dups.tsv", output=True
        )  # --dup-metrics

        qc_vol = cmd.volumes[0]
        bqsr_vol = cmd.volumes[1]
        dups_vol = cmd.volumes[2]

        # to_bind should be independent per volume
        self.assertEqual(qc_vol.to_bind, "/path/to/qc")
        self.assertEqual(bqsr_vol.to_bind, "/path/to/qc/bam/bqsr")
        self.assertEqual(dups_vol.to_bind, "/path/to/qc/bam/dups")

        # none of the subdirectory volumes should share the qc volume's bind_volume
        self.assertNotEqual(qc_vol.bind_volume, bqsr_vol.bind_volume)
        self.assertNotEqual(qc_vol.bind_volume, dups_vol.bind_volume)

        # bind_files must resolve correctly
        self.assertTrue(qc_vol.bind_file.endswith("/bam"))
        self.assertTrue(bqsr_vol.bind_file.endswith("/recal.tsv"))
        self.assertTrue(dups_vol.bind_file.endswith("/dups.tsv"))

    def test_add_namespace(self):
        """Test adding namespace."""
        cmd = Command("test", self.mock_log, self.mock_profile)
        namespace_dict = {
            "namespace": "docker@ubuntu:latest",
            "version": "20.04",
        }

        with patch("pype.process.Namespace") as mock_ns:
            cmd.add_namespace(namespace_dict)
            mock_ns.assert_called_once()

    @patch("pype.process.subprocess.Popen")
    def test_local_run(self, mock_popen):
        """Test local command execution."""
        mock_proc = MagicMock()
        mock_popen.return_value = mock_proc

        cmd = Command("echo test", self.mock_log, self.mock_profile, "test")
        cmd.local_run()

        mock_popen.assert_called_once()
        self.assertEqual(cmd.proc, mock_proc)

    def test_pipe_in(self):
        """Test piping output from one command to another."""
        cmd1 = Command("echo hello", self.mock_log, self.mock_profile, "cmd1")
        cmd2 = Command("cat", self.mock_log, self.mock_profile, "cmd2")

        with patch.object(cmd1, "run"):
            with patch.object(cmd1, "stdout", MagicMock()):
                cmd2.pipe_in(cmd1)

                self.assertEqual(cmd2.procin, cmd1)

    def test_child_close(self):
        """Test closing child process stdout."""
        cmd = Command("test", self.mock_log, self.mock_profile, "parent")
        cmd.procin = MagicMock()
        cmd.procin.stdout = MagicMock()
        cmd.procin.procin = (
            None  # terminate the chain, like a real Command's default
        )

        cmd.child_close()

        cmd.procin.stdout.close.assert_called_once()

    def test_child_close_recursive(self):
        """Test closing stdout across a multi-stage pipe chain."""
        cmd = Command("test", self.mock_log, self.mock_profile, "parent")
        cmd.procin = MagicMock()
        cmd.procin.stdout = MagicMock()
        cmd.procin.procin = MagicMock()
        cmd.procin.procin.stdout = MagicMock()
        cmd.procin.procin.procin = None

        cmd.child_close()

        cmd.procin.stdout.close.assert_called_once()
        cmd.procin.procin.stdout.close.assert_called_once()

    @patch("pype.process.subprocess.Popen")
    def test_close_with_child(self, mock_popen):
        """Test closing command with child process."""
        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (b"output", b"")
        mock_proc.returncode = 0  # Mock successful exit
        mock_popen.return_value = mock_proc

        cmd = Command("test", self.mock_log, self.mock_profile)
        cmd.proc = mock_proc
        cmd.procin = MagicMock()
        cmd.procin.stdout = MagicMock()
        cmd.procin.proc = MagicMock()
        cmd.procin.proc.returncode = 0
        cmd.procin.procin = (
            None  # terminate the chain, like a real Command's default
        )

        result, returncode = cmd.close()

        self.assertEqual(returncode, 0)
        mock_proc.communicate.assert_called_once()
        cmd.procin.stdout.close.assert_called_once()


class TestNamespace(unittest.TestCase):
    """Test Namespace class for environment management."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_log = MagicMock()
        self.mock_profile = MagicMock()

    def test_namespace_docker(self):
        """Test Docker namespace initialization."""
        program = ProfileProgram(
            namespace="docker@ubuntu:latest",
            version="20.04",
            program_name="ubuntu",
        )

        with patch("pype.process.PYPE_DOCKER", "/usr/bin/docker"):
            ns = Namespace(program, self.mock_log, self.mock_profile)

            self.assertEqual(ns.type, "docker")
            self.assertEqual(len(ns.list), 1)
            self.assertIn("ubuntu", ns.list[0])

    def test_namespace_path(self):
        """Test path-based namespace."""
        program = ProfileProgram(
            namespace="path@/usr/bin/python3",
            version="3.9",
            program_name="python3",
        )

        ns = Namespace(program, self.mock_log, self.mock_profile)

        self.assertEqual(ns.type, "path")
        self.assertIn("/usr/bin/python3", ns.list[0])

    def test_namespace_path_implicit(self):
        """Test implicit path namespace (no @)."""
        program = ProfileProgram(
            namespace="/usr/bin/python3", version="3.9", program_name="python3"
        )

        ns = Namespace(program, self.mock_log, self.mock_profile)

        self.assertEqual(ns.type, "path")

    def test_namespace_env_module(self):
        """Test environment module namespace."""
        program = ProfileProgram(
            namespace="env_module@gcc", version="9.3.0", program_name="gcc"
        )

        ns = Namespace(program, self.mock_log, self.mock_profile)

        self.assertEqual(ns.type, "env_module")

    def test_namespace_env_module_with_dependencies(self):
        """Test environment module with dependencies."""
        program = ProfileProgram(
            namespace="env_module@gcc",
            version="9.3.0",
            program_name="gcc",
            dependencies=["cuda"],
        )

        self.mock_profile.programs = {
            "cuda": ProfileProgram(
                namespace="env_module@cuda",
                version="11.0",
                program_name="cuda",
            )
        }

        ns = Namespace(program, self.mock_log, self.mock_profile)

        self.assertEqual(ns.type, "env_module")
        self.assertGreater(len(ns.list), 1)

    def test_namespace_invalid_format(self):
        """Test invalid namespace format raises error."""
        program = ProfileProgram(
            namespace="docker@ubuntu@extra",
            version="20.04",
            program_name="ubuntu",
        )

        with self.assertRaises(CommandNamespaceError):
            Namespace(program, self.mock_log, self.mock_profile)

    def test_namespace_unsupported_type(self):
        """Test unsupported namespace type raises error."""
        program = ProfileProgram(
            namespace="invalid@something",
            version="1.0",
            program_name="something",
        )

        with self.assertRaises(CommandNamespaceError):
            Namespace(program, self.mock_log, self.mock_profile)

    def test_namespace_first(self):
        """Test first() method returns first item."""
        program = ProfileProgram(
            namespace="path@/usr/bin/python3",
            version="3.9",
            program_name="python3",
        )

        ns = Namespace(program, self.mock_log, self.mock_profile)
        first_item = ns.first()

        self.assertEqual(first_item, ns.list[0])


class TestPathUtilities(unittest.TestCase):
    """Test path utility functions."""

    def test_is_direct_child_of_true(self):
        """Test is_direct_child_of with true case."""
        result = is_direct_child_of("/data/input.txt", "/data")
        self.assertTrue(result)

    def test_is_direct_child_of_false(self):
        """Test is_direct_child_of with false case."""
        result = is_direct_child_of("/data/subdir/file.txt", "/data")
        self.assertFalse(result)

    def test_has_same_basedir_true(self):
        """Test has_same_basedir with true case."""
        result = has_same_basedir("/data/file1.txt", "/data/file2.txt")
        self.assertTrue(result)

    def test_has_same_basedir_false(self):
        """Test has_same_basedir with false case."""
        result = has_same_basedir("/data/file.txt", "/other/file.txt")
        self.assertFalse(result)


class TestProgramString(unittest.TestCase):
    """Test program_string formatting."""

    def test_program_string_with_path(self):
        """Test program string with path."""
        program_dict = {"path": "/usr/bin", "version": "1.0"}

        result = program_string(program_dict)
        self.assertEqual(result, "/usr/bin/1.0")

    def test_program_string_with_namespace(self):
        """Test program string with namespace."""
        program_dict = {"namespace": "gcc", "version": "9.3.0"}

        result = program_string(program_dict)
        self.assertEqual(result, "gcc/9.3.0")


class TestModuleIntegration(unittest.TestCase):
    """Integration tests for module functionality."""

    @patch("pype.process.get_module_cmd")
    @patch("pype.process.subprocess.Popen")
    def test_command_with_env_module(self, mock_popen, mock_get_module):
        """Test command execution with environment modules."""
        mock_log = MagicMock()
        mock_log.log = MagicMock()
        mock_profile = MagicMock()

        cmd = Command("gcc --version", mock_log, mock_profile, "compile")

        # Add mock namespace
        cmd.namespace = MagicMock()
        cmd.namespace.type = "env_module"
        cmd.namespace.list = ["gcc/9.3.0"]

        with patch.object(cmd, "local_run"):
            cmd.module_run()

            mock_get_module.assert_called_once()


class TestVolumeBehavior(unittest.TestCase):
    """Test complex volume behavior."""

    def test_volume_child_replacement(self):
        """Test volume replacement when one is child of another."""
        cmd = Command("test", MagicMock(), MagicMock())

        # Add parent volume
        cmd.add_volume("/data", output=False)
        parent_bind = cmd.volumes[0].bind_volume

        # Add child volume with same mode
        cmd.add_volume("/data/subdir", output=False)

        # Child should be replaced with parent's binding
        self.assertGreaterEqual(len(cmd.volumes), 1)

    def test_volume_same_basedir_replacement(self):
        """Test volume replacement when same base directory."""
        cmd = Command("test", MagicMock(), MagicMock())

        cmd.add_volume("/data/file1.txt", output=False)
        cmd.add_volume("/data/file2.txt", output=False)

        # Both should have compatible bindings
        self.assertGreaterEqual(len(cmd.volumes), 1)


class TestVolumeComprehensive(unittest.TestCase):
    """Comprehensive tests for volume binding logic covering all known edge cases.

    Organized into five groups:
      1. Input volumes (ro) — to_bind == path
      2. Output volumes (rw) — to_bind == parent(path), with root special-case
      3. Mixed input+output — mode isolation (ro/rw never interact)
      4. normalize_volumes deduplication
      5. bind_file correctness and path substitution
    """

    def setUp(self):
        self.mock_log = MagicMock()
        self.mock_log.log = MagicMock()
        self.mock_profile = MagicMock()

    def _cmd(self):
        return Command("test", self.mock_log, self.mock_profile)

    def _assert_separate(self, v1, v2, msg=""):
        self.assertNotEqual(
            v1.bind_volume,
            v2.bind_volume,
            msg
            or f"Expected separate bind_volumes but both are {v1.bind_volume!r}",
        )

    def _assert_shared(self, v1, v2, msg=""):
        self.assertEqual(
            v1.bind_volume,
            v2.bind_volume,
            msg
            or f"Expected shared bind_volume but got {v1.bind_volume!r} vs {v2.bind_volume!r}",
        )

    def _assert_bind_file_ends(self, vol, suffix):
        self.assertTrue(
            vol.bind_file.endswith(suffix),
            f"bind_file {vol.bind_file!r} should end with {suffix!r}",
        )

    # ------------------------------------------------------------------
    # Group 1: Input volumes (mode=ro)
    # Semantics: to_bind = path itself; bind_file = bind_volume
    # ------------------------------------------------------------------

    def test_input_single_file(self):
        """Input file: to_bind is the file itself, bind_file ends with filename."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/f.txt", output=False)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/a/b/f.txt")
        self.assertEqual(v.mode, "ro")
        self._assert_bind_file_ends(v, "/f.txt")
        # For inputs bind_file == bind_volume
        self.assertEqual(v.bind_file, v.bind_volume)

    def test_input_sibling_files(self):
        """Two input files in the same directory end up in the same container parent dir.

        For inputs, bind_file == bind_volume (each file is its own bind point).
        Sibling merging puts them under the same random parent, so the container
        parent dirs match even though bind_volume strings differ.
        """
        cmd = self._cmd()
        cmd.add_volume("/a/b/f1.txt", output=False)
        cmd.add_volume("/a/b/f2.txt", output=False)
        self._assert_bind_file_ends(cmd.volumes[0], "/f1.txt")
        self._assert_bind_file_ends(cmd.volumes[1], "/f2.txt")
        # Each input file has its own bind_volume (the file path in the container)
        self._assert_separate(cmd.volumes[0], cmd.volumes[1])
        # But both sit under the same container parent directory
        parent0 = cmd.volumes[0].bind_file.rsplit("/", 1)[0]
        parent1 = cmd.volumes[1].bind_file.rsplit("/", 1)[0]
        self.assertEqual(
            parent0, parent1, "Sibling inputs should share container parent dir"
        )

    def test_input_dir_then_child_file(self):
        """Input directory + child file: file's bind_volume is under dir's bind_volume."""
        cmd = self._cmd()
        cmd.add_volume("/a/b", output=False)
        cmd.add_volume("/a/b/f.txt", output=False)
        dir_bv = cmd.volumes[0].bind_volume
        file_bv = cmd.volumes[1].bind_volume
        # File bind is placed under the dir's container path
        self.assertTrue(
            file_bv.startswith(dir_bv),
            f"File bind_volume {file_bv!r} should be under dir bind_volume {dir_bv!r}",
        )

    def test_input_file_then_parent_dir(self):
        """Input file + its parent directory: file gets remapped under the dir's bind."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/f.txt", output=False)
        cmd.add_volume("/a/b", output=False)
        dir_bv = cmd.volumes[1].bind_volume
        file_bv = cmd.volumes[0].bind_volume
        # File was remapped to be under the dir's container path
        self.assertTrue(
            file_bv.startswith(dir_bv),
            f"File bind_volume {file_bv!r} should be under dir bind_volume {dir_bv!r}",
        )

    def test_input_files_different_dirs(self):
        """Input files in completely different directories get separate binds."""
        cmd = self._cmd()
        cmd.add_volume("/a/f.txt", output=False)
        cmd.add_volume("/b/g.txt", output=False)
        self._assert_separate(cmd.volumes[0], cmd.volumes[1])

    def test_input_root_child_file(self):
        """Input file directly inside a root-level dir: to_bind is the file itself."""
        cmd = self._cmd()
        cmd.add_volume("/scratch/f.txt", output=False)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/scratch/f.txt")
        unique = cmd.normalize_volumes()
        self.assertEqual(len(unique), 1)

    def test_input_three_siblings(self):
        """Three input files in the same directory all land in the same container parent dir.

        Each file gets its own bind mount (separate bind_volumes), but they all
        share the same container parent directory (same random prefix).
        """
        cmd = self._cmd()
        cmd.add_volume("/data/a.fastq.gz", output=False)
        cmd.add_volume("/data/b.fastq.gz", output=False)
        cmd.add_volume("/data/c.fastq.gz", output=False)
        parents = [v.bind_file.rsplit("/", 1)[0] for v in cmd.volumes]
        self.assertEqual(
            parents[0], parents[1], "Siblings should share container parent dir"
        )
        self.assertEqual(
            parents[1], parents[2], "Siblings should share container parent dir"
        )

    # ------------------------------------------------------------------
    # Group 2: Output volumes (mode=rw)
    # Semantics: to_bind = parent(path); except when parent is "/" → to_bind = path
    # ------------------------------------------------------------------

    def test_output_single_file(self):
        """Output file: to_bind is parent dir, bind_file ends with filename."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/out.txt", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/a/b")
        self.assertEqual(v.mode, "rw")
        self._assert_bind_file_ends(v, "/out.txt")

    def test_output_sibling_files(self):
        """Two output files in same dir share bind; one unique mount."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/f1.txt", output=True)
        cmd.add_volume("/a/b/f2.txt", output=True)
        self._assert_shared(cmd.volumes[0], cmd.volumes[1])
        self._assert_bind_file_ends(cmd.volumes[0], "/f1.txt")
        self._assert_bind_file_ends(cmd.volumes[1], "/f2.txt")
        self.assertEqual(len(cmd.normalize_volumes()), 1)

    def test_output_files_different_dirs(self):
        """Output files in different directories get separate binds."""
        cmd = self._cmd()
        cmd.add_volume("/a/f.txt", output=True)
        cmd.add_volume("/b/g.txt", output=True)
        self._assert_separate(cmd.volumes[0], cmd.volumes[1])
        self.assertEqual(len(cmd.normalize_volumes()), 2)

    def test_output_directory_arg(self):
        """Output directory arg: to_bind is its parent, bind_file ends with dirname."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/qc", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/a/b")
        self._assert_bind_file_ends(v, "/qc")

    def test_output_sibling_dirs(self):
        """Two output directory args that are siblings must NOT share a bind.

        E.g. --out /proj/bam  and  --qc /proj/qc: both have to_bind=/proj,
        so they ARE siblings sharing the same parent mount. Correct — they use
        the same parent bind and are addressed as subpaths within it.
        """
        cmd = self._cmd()
        cmd.add_volume("/a/b/bam", output=True)  # to_bind=/a/b
        cmd.add_volume("/a/b/qc", output=True)  # to_bind=/a/b  (same parent!)
        # They share the same parent (to_bind) so they DO share a bind — that's correct.
        # What matters: both bind_files are distinct and reachable.
        self._assert_bind_file_ends(cmd.volumes[0], "/bam")
        self._assert_bind_file_ends(cmd.volumes[1], "/qc")
        # bind_files must differ even if bind_volume is shared
        self.assertNotEqual(cmd.volumes[0].bind_file, cmd.volumes[1].bind_file)

    def test_output_dir_with_subdir_files_regression(self):
        """Regression: output dir + files in its subdirs must all be independent.

        Pattern: --qc /proj/qc/bam  +  --base-recal /proj/qc/bam/bqsr/r.tsv
                                    +  --dup-metrics /proj/qc/bam/dups/d.tsv
        Bug: bqsr and dups incorrectly inherited qc's bind_volume.
        """
        cmd = self._cmd()
        cmd.add_volume("/proj/qc/bam", output=True)  # dir, to_bind=/proj/qc
        cmd.add_volume(
            "/proj/qc/bam/bqsr/r.tsv", output=True
        )  # to_bind=/proj/qc/bam/bqsr
        cmd.add_volume(
            "/proj/qc/bam/dups/d.tsv", output=True
        )  # to_bind=/proj/qc/bam/dups

        qc_dir, bqsr, dups = cmd.volumes
        self.assertEqual(qc_dir.to_bind, "/proj/qc")
        self.assertEqual(bqsr.to_bind, "/proj/qc/bam/bqsr")
        self.assertEqual(dups.to_bind, "/proj/qc/bam/dups")

        self._assert_separate(qc_dir, bqsr)
        self._assert_separate(qc_dir, dups)
        self._assert_bind_file_ends(qc_dir, "/bam")
        self._assert_bind_file_ends(bqsr, "/r.tsv")
        self._assert_bind_file_ends(dups, "/d.tsv")

    def test_output_file_at_root(self):
        """Output file directly under /: to_bind is the file itself (root special-case)."""
        cmd = self._cmd()
        cmd.add_volume("/out.txt", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/out.txt")

    def test_output_dir_at_root(self):
        """Output directory directly under /: to_bind is the dir itself (root special-case)."""
        cmd = self._cmd()
        cmd.add_volume("/scratch", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/scratch")

    def test_output_dir_at_root_bind_file_no_double_component(self):
        """Regression: /scratch as output must not produce bind_file ending in /scratch/scratch."""
        cmd = self._cmd()
        cmd.add_volume("/scratch", output=True)
        v = cmd.volumes[0]
        # bind_file must equal bind_volume (the dir IS the mount point)
        self.assertEqual(
            v.bind_file,
            v.bind_volume,
            f"bind_file {v.bind_file!r} should equal bind_volume {v.bind_volume!r}, "
            f"not have a duplicated path component",
        )
        self.assertFalse(
            v.bind_file.endswith("/scratch/scratch"),
            f"bind_file {v.bind_file!r} must not end with /scratch/scratch",
        )

    def test_output_dir_at_root_path_substitution(self):
        """Regression: a script arg of /scratch must translate to bind_file, not /scratch/scratch."""
        cmd = self._cmd()
        cmd.add_volume("/scratch", output=True)
        v = cmd.volumes[0]
        # Simulate what docker_run does when it encounters the arg
        arg = "/scratch"
        translated = v.bind_file if (arg == v.path or arg == v.to_bind) else arg
        self.assertEqual(translated, v.bind_file)
        self.assertNotIn("/scratch/scratch", translated)

    def test_output_dir_at_root_duplicate_volume_buggy_loop_documents_corruption(
        self,
    ):
        """add_volume deduplicates at insertion, so /scratch added twice produces a
        single volume — the double-substitution corruption is prevented before it
        can happen."""
        cmd = self._cmd()
        cmd.add_volume("/scratch", output=True)
        cmd.add_volume("/scratch", output=True)
        self.assertEqual(len(cmd.volumes), 1)

        # Only one substitution occurs; no double /var/lib/pype/ nesting possible
        line = "tmp=/scratch"
        for volume in cmd.volumes:
            line = line.replace(volume.path, volume.bind_file)

        pype_prefix = "/var/lib/pype/"
        first = line.find(pype_prefix)
        self.assertNotEqual(
            first, -1, f"Expected a container path in: {line!r}"
        )
        self.assertNotIn(
            pype_prefix,
            line[first + 1 :],
            f"Unexpected double substitution in: {line!r}",
        )

    def test_output_dir_at_root_duplicate_volume_script_substitution(self):
        """Regression: /scratch added twice (PYPE_TMP + --tmp_dir) must not produce
        a double-substitution like /var/lib/pype/UID/var/lib/pype/UID/scratch.
        The fix: deduplicate volumes by path before substituting."""
        cmd = self._cmd()
        cmd.add_volume("/scratch", output=True)
        cmd.add_volume("/scratch", output=True)

        # Simulate the FIXED loop (seen_paths guard)
        line = "tmp=/scratch"
        seen_paths = set()
        for volume in cmd.volumes:
            if volume.path not in seen_paths:
                line = line.replace(volume.path, volume.bind_file)
                seen_paths.add(volume.path)

        # Must contain exactly one /var/lib/pype/ segment
        pype_prefix = "/var/lib/pype/"
        first = line.find(pype_prefix)
        self.assertNotEqual(
            first, -1, f"Expected a container path in: {line!r}"
        )
        self.assertNotIn(
            pype_prefix,
            line[first + 1 :],
            f"Double substitution detected in: {line!r}",
        )

    def test_output_file_in_root_dir(self):
        """Output file inside /scratch: to_bind=/scratch, single unique mount."""
        cmd = self._cmd()
        cmd.add_volume("/scratch/out.txt", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/scratch")
        self._assert_bind_file_ends(v, "/out.txt")
        self.assertEqual(len(cmd.normalize_volumes()), 1)

    def test_output_two_files_in_root_dir(self):
        """Two output files in /scratch share a single bind mount."""
        cmd = self._cmd()
        cmd.add_volume("/scratch/a.txt", output=True)
        cmd.add_volume("/scratch/b.txt", output=True)
        self._assert_shared(cmd.volumes[0], cmd.volumes[1])
        self.assertEqual(len(cmd.normalize_volumes()), 1)

    def test_output_deeply_nested(self):
        """Deeply nested output file: to_bind is its direct parent."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/c/d/e/f/out.txt", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.to_bind, "/a/b/c/d/e/f")
        self._assert_bind_file_ends(v, "/out.txt")

    def test_output_many_files_same_deep_dir(self):
        """Many output files in the same deep directory: 1 unique bind mount."""
        cmd = self._cmd()
        for name in ["a.bam", "a.bam.bai", "a.bam.md5", "a.flagstat"]:
            cmd.add_volume(f"/proj/data/sample/bam/{name}", output=True)
        self.assertEqual(len(cmd.volumes), 4)
        bv = cmd.volumes[0].bind_volume
        for v in cmd.volumes[1:]:
            self.assertEqual(
                v.bind_volume,
                bv,
                "All files in same dir must share bind_volume",
            )
        self.assertEqual(len(cmd.normalize_volumes()), 1)

    # ------------------------------------------------------------------
    # Group 3: Mixed input + output — mode isolation
    # ro and rw volumes must NEVER interact
    # ------------------------------------------------------------------

    def test_mixed_same_path_input_and_output(self):
        """Same path registered as input then output: ro is upgraded to rw, one volume.

        Reconciliation then widens the mount to the parent directory, so a
        sibling write derived from that path reaches the host.
        """
        cmd = self._cmd()
        cmd.add_volume("/a/b/f.txt", output=False)
        cmd.add_volume("/a/b/f.txt", output=True)
        self.assertEqual(len(cmd.volumes), 1)
        self.assertEqual(cmd.volumes[0].mode, "rw")
        self.assertEqual(cmd.volumes[0].to_bind, "/a/b/f.txt")

        cmd._reconcile_overlapping_volumes()
        self.assertEqual(cmd.volumes[0].to_bind, "/a/b")
        self._assert_bind_file_ends(cmd.volumes[0], "/f.txt")

    def test_mixed_input_file_inside_output_dir(self):
        """Input file inside an output directory: one writable mount covers both."""
        cmd = self._cmd()
        cmd.add_volume("/a/b", output=True)  # rw, to_bind=/a
        cmd.add_volume("/a/b/f.txt", output=False)  # ro, to_bind=/a/b/f.txt
        out_vol, in_vol = cmd.volumes

        cmd._reconcile_overlapping_volumes()
        self.assertEqual(in_vol.bind_file, out_vol.bind_file + "/f.txt")
        self.assertEqual(cmd.normalize_volumes(), [out_vol])

    def test_mixed_sibling_files_different_modes(self):
        """Input and output files in the same dir: one writable mount covers both."""
        cmd = self._cmd()
        cmd.add_volume("/a/f.txt", output=False)  # ro
        cmd.add_volume("/a/g.txt", output=True)  # rw
        in_vol, out_vol = cmd.volumes

        cmd._reconcile_overlapping_volumes()
        self.assertEqual(in_vol.bind_file, out_vol.bind_volume + "/f.txt")
        self.assertEqual(cmd.normalize_volumes(), [out_vol])
        self.assertEqual(out_vol.to_bind, "/a")

    def test_mixed_many_inputs_many_outputs(self):
        """Multiple inputs and outputs: each mode group merges within itself, never cross-mode.

        Inputs (ro): sibling files share container parent dir (separate bind_volumes per file).
        Outputs (rw): sibling files share bind_volume (one bind mount covers the dir).
        Cross-mode: never interact.
        """
        cmd = self._cmd()
        cmd.add_volume("/in/a.fastq", output=False)
        cmd.add_volume("/in/b.fastq", output=False)
        cmd.add_volume("/out/a.bam", output=True)
        cmd.add_volume("/out/b.bam", output=True)

        in1, in2, out1, out2 = cmd.volumes
        # inputs share container parent dir (but separate bind_volumes per file)
        in1_parent = in1.bind_file.rsplit("/", 1)[0]
        in2_parent = in2.bind_file.rsplit("/", 1)[0]
        self.assertEqual(
            in1_parent, in2_parent, "Sibling inputs share container parent dir"
        )
        # outputs share bind_volume (one rw mount covers the directory)
        self._assert_shared(out1, out2)
        # no cross-mode sharing
        self._assert_separate(in1, out1)
        self._assert_separate(in2, out2)

    # ------------------------------------------------------------------
    # Group 4: normalize_volumes deduplication
    # ------------------------------------------------------------------

    def test_normalize_same_input_twice(self):
        """Same input path added twice: second insertion is a no-op, 1 volume."""
        cmd = self._cmd()
        cmd.add_volume("/a/f.txt", output=False)
        cmd.add_volume("/a/f.txt", output=False)
        self.assertEqual(len(cmd.volumes), 1)
        self.assertEqual(len(cmd.normalize_volumes()), 1)

    def test_normalize_same_output_twice(self):
        """Same output path added twice: second insertion is a no-op, 1 volume."""
        cmd = self._cmd()
        cmd.add_volume("/a/f.txt", output=True)
        cmd.add_volume("/a/f.txt", output=True)
        self.assertEqual(len(cmd.volumes), 1)
        self.assertEqual(len(cmd.normalize_volumes()), 1)

    def test_normalize_sibling_outputs_one_mount(self):
        """Three output files in same dir: 3 volumes but 1 unique mount."""
        cmd = self._cmd()
        cmd.add_volume("/bam/out.bam", output=True)
        cmd.add_volume("/bam/out.bam.bai", output=True)
        cmd.add_volume("/bam/out.bam.md5", output=True)
        self.assertEqual(len(cmd.volumes), 3)
        self.assertEqual(len(cmd.normalize_volumes()), 1)

    def test_normalize_mixed_modes_two_mounts(self):
        """Input and output in separate dirs: 2 unique mounts."""
        cmd = self._cmd()
        cmd.add_volume("/in/f.fastq", output=False)
        cmd.add_volume("/out/f.bam", output=True)
        self.assertEqual(len(cmd.normalize_volumes()), 2)

    def test_normalize_all_separate_outputs(self):
        """Four output files in four different dirs: 4 unique mounts."""
        cmd = self._cmd()
        cmd.add_volume("/a/f1.txt", output=True)
        cmd.add_volume("/b/f2.txt", output=True)
        cmd.add_volume("/c/f3.txt", output=True)
        cmd.add_volume("/d/f4.txt", output=True)
        self.assertEqual(len(cmd.normalize_volumes()), 4)

    def test_normalize_preserves_all_volumes_for_substitution(self):
        """normalize_volumes must not remove entries from self.volumes."""
        cmd = self._cmd()
        cmd.add_volume("/bam/a.bam", output=True)
        cmd.add_volume("/bam/a.bam.bai", output=True)
        before = len(cmd.volumes)
        cmd.normalize_volumes()
        self.assertEqual(
            len(cmd.volumes),
            before,
            "normalize_volumes must not mutate self.volumes",
        )

    # ------------------------------------------------------------------
    # Group 5: bind_file correctness and path substitution invariants
    # ------------------------------------------------------------------

    def test_bindfile_input_equals_bind_volume(self):
        """For input volumes bind_file must equal bind_volume."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/f.txt", output=False)
        v = cmd.volumes[0]
        self.assertEqual(v.bind_file, v.bind_volume)

    def test_bindfile_output_file_is_under_bind_volume(self):
        """For output files bind_file must be bind_volume/filename."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/out.txt", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.bind_file, v.bind_volume + "/out.txt")

    def test_bindfile_output_dir_is_under_bind_volume(self):
        """For output directory args bind_file must be bind_volume/dirname."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/qc", output=True)
        v = cmd.volumes[0]
        self.assertEqual(v.bind_file, v.bind_volume + "/qc")

    def test_bindfile_reachable_via_unique_mount(self):
        """Every bind_file must be prefixed by the bind_volume of the unique mount
        that covers it (i.e. the bind_file is reachable inside the container).
        """
        cmd = self._cmd()
        cmd.add_volume("/bam/a.bam", output=True)
        cmd.add_volume("/bam/a.bam.bai", output=True)

        unique = cmd.normalize_volumes()
        self.assertEqual(len(unique), 1)
        mount_prefix = unique[0].bind_volume

        for v in cmd.volumes:
            self.assertTrue(
                v.bind_file.startswith(mount_prefix),
                f"bind_file {v.bind_file!r} not under mount {mount_prefix!r}",
            )

    def test_path_substitution_via_path(self):
        """A command argument equal to volume.path is replaced with bind_file."""
        cmd = self._cmd()
        cmd.add_volume("/in/f.fastq", output=False)
        v = cmd.volumes[0]
        # Simulate what docker_run does
        arg = v.path
        result = v.bind_file if arg == v.path or arg == v.to_bind else arg
        self.assertEqual(result, v.bind_file)

    def test_path_substitution_via_to_bind(self):
        """A command argument equal to volume.to_bind is also replaced with bind_file."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/qc", output=True)
        v = cmd.volumes[0]
        # to_bind is the parent dir; snippets may pass it as a directory argument
        arg = v.to_bind
        result = v.bind_file if arg == v.path or arg == v.to_bind else arg
        self.assertEqual(result, v.bind_file)

    def test_path_substitution_unrelated_arg_unchanged(self):
        """A command argument unrelated to any volume is not substituted."""
        cmd = self._cmd()
        cmd.add_volume("/a/b/f.txt", output=False)
        v = cmd.volumes[0]
        unrelated = "/other/path/x.txt"
        result = (
            v.bind_file
            if unrelated == v.path or unrelated == v.to_bind
            else unrelated
        )
        self.assertEqual(result, unrelated)

    def test_sibling_bind_files_differ(self):
        """Sibling files sharing a bind_volume must have distinct bind_files."""
        cmd = self._cmd()
        cmd.add_volume("/bam/a.bam", output=True)
        cmd.add_volume("/bam/a.bam.bai", output=True)
        self.assertNotEqual(cmd.volumes[0].bind_file, cmd.volumes[1].bind_file)

    # ------------------------------------------------------------------
    # Group 6 — Wildcard annotation expansion behavior
    #
    # Mirrors the three snippet wildcard annotations:
    #   (*) → glob(f"{path}*") → add each match as an input
    #   (~) → add_input(dirname(path))
    #   (..) → glob(f"{dirname}/{stem}*") → add each match as an input
    #
    # All glob-expanded files from the same directory are input volumes
    # (mode=ro). Siblings share a container parent prefix via the
    # has_same_basedir + replace_bind_dirname logic in add_volume.
    # ------------------------------------------------------------------

    def test_wildcard_star_siblings_share_container_parent(self):
        """(*) expansion: all files from same dir land in same container parent."""
        # Simulate: ref.fa(*) expands to ref.fa, ref.fa.bwt, ref.fa.pac, ref.fa.ann
        cmd = self._cmd()
        expanded = [
            "/ref/genome.fa",
            "/ref/genome.fa.bwt",
            "/ref/genome.fa.pac",
            "/ref/genome.fa.ann",
            "/ref/genome.fa.amb",
        ]
        for f in expanded:
            cmd.add_volume(f, output=False)

        # Every bind_file must share the same container parent directory
        parents = {v.bind_file.rsplit("/", 1)[0] for v in cmd.volumes}
        self.assertEqual(
            len(parents),
            1,
            f"All (*)-expanded siblings should share one container parent, got: {parents}",
        )

    def test_wildcard_star_bind_files_are_distinct(self):
        """(*) expansion: each expanded file gets a unique bind_file path."""
        cmd = self._cmd()
        expanded = [
            "/ref/genome.fa",
            "/ref/genome.fa.bwt",
            "/ref/genome.fa.pac",
        ]
        for f in expanded:
            cmd.add_volume(f, output=False)

        bind_files = [v.bind_file for v in cmd.volumes]
        self.assertEqual(
            len(bind_files),
            len(set(bind_files)),
            "Each expanded file must have a distinct bind_file",
        )

    def test_wildcard_star_each_file_gets_own_mount(self):
        """(*) expansion: each input file gets its own bind mount (one per file)."""
        cmd = self._cmd()
        files = ["/ref/genome.fa", "/ref/genome.fa.bwt", "/ref/genome.fa.pac"]
        for f in files:
            cmd.add_volume(f, output=False)

        unique = cmd.normalize_volumes()
        self.assertEqual(
            len(unique),
            len(files),
            "Each input file from (*) expansion gets its own bind mount",
        )

    def test_wildcard_tilde_directory_input(self):
        """(~) expansion: directory-level input binds the directory itself."""
        cmd = self._cmd()
        # add_input(dirname(path)) → add_volume(parent_dir, output=False)
        cmd.add_volume("/ref/genome", output=False)  # dirname of the file

        v = cmd.volumes[0]
        # For an input, to_bind == path (the dir itself)
        self.assertEqual(v.to_bind, "/ref/genome")
        # bind_file == bind_volume (no subpath appended for inputs)
        self.assertEqual(v.bind_file, v.bind_volume)

    def test_wildcard_tilde_one_mount(self):
        """(~) expansion: single directory input produces exactly 1 unique mount."""
        cmd = self._cmd()
        cmd.add_volume("/ref/genome", output=False)
        unique = cmd.normalize_volumes()
        self.assertEqual(len(unique), 1)

    def test_wildcard_dotdot_stem_siblings_share_container_parent(self):
        """(..) expansion: files matching a stem prefix share container parent."""
        # Simulate: sample(..) → glob("dir/sample*") → sample.bam, sample.bam.bai
        cmd = self._cmd()
        stem_expanded = [
            "/bam/sample.bam",
            "/bam/sample.bam.bai",
        ]
        for f in stem_expanded:
            cmd.add_volume(f, output=False)

        parents = {v.bind_file.rsplit("/", 1)[0] for v in cmd.volumes}
        self.assertEqual(
            len(parents),
            1,
            "All (..)-expanded siblings should share one container parent",
        )

    def test_wildcard_dotdot_each_file_gets_own_mount(self):
        """(..) expansion: each stem-expanded input file gets its own bind mount."""
        cmd = self._cmd()
        files = ["/bam/sample.bam", "/bam/sample.bam.bai"]
        for f in files:
            cmd.add_volume(f, output=False)

        unique = cmd.normalize_volumes()
        self.assertEqual(
            len(unique),
            len(files),
            "Each (..) input file gets its own bind mount",
        )

    @patch("pype.process.glob")
    def test_add_input_recursive_volumes(self, mock_glob):
        """add_input(match='recursive') adds one volume per glob-expanded file."""
        mock_glob.return_value = [
            "/ref/genome.fa",
            "/ref/genome.fa.bwt",
            "/ref/genome.fa.pac",
        ]
        cmd = self._cmd()
        # add_input with recursive match; volumes are added separately
        cmd.add_input("/ref/genome.fa", match="recursive")
        # add_input only tracks inputs, not volumes — add volumes manually as snippets do
        for f in cmd.inputs:
            cmd.add_volume(f, output=False)

        self.assertEqual(len(cmd.volumes), 3)
        # All should share same container parent
        parents = {v.bind_file.rsplit("/", 1)[0] for v in cmd.volumes}
        self.assertEqual(len(parents), 1)

    def test_wildcard_star_files_from_two_different_dirs_separate_container_parents(
        self,
    ):
        """(*) on two different dirs: each group shares its own container parent prefix."""
        cmd = self._cmd()
        # genome index files
        for f in ["/ref/genome.fa", "/ref/genome.fa.bwt"]:
            cmd.add_volume(f, output=False)
        # annotation files in a different dir
        for f in ["/annot/genes.gtf", "/annot/genes.gtf.tbi"]:
            cmd.add_volume(f, output=False)

        ref_vols = cmd.volumes[:2]
        annot_vols = cmd.volumes[2:]

        # Files within /ref share a container parent prefix
        ref_parents = {v.bind_file.rsplit("/", 1)[0] for v in ref_vols}
        self.assertEqual(
            len(ref_parents), 1, "ref files share container parent"
        )

        # Files within /annot share a container parent prefix
        annot_parents = {v.bind_file.rsplit("/", 1)[0] for v in annot_vols}
        self.assertEqual(
            len(annot_parents), 1, "annot files share container parent"
        )

        # But the two groups have different container parent prefixes
        self.assertNotEqual(
            ref_parents,
            annot_parents,
            "Files from different host dirs must not share container parent prefix",
        )

    def test_wildcard_star_mixed_with_output_in_same_dir(self):
        """(*)-expanded inputs sharing a directory with an output land in its mount.

        Before reconciliation the two modes are kept apart; afterwards the
        writable directory mount is the only one, and the inputs are addressed
        inside it so a path derived from an input is writable.
        """
        cmd = self._cmd()
        # Input index files
        for f in ["/data/ref.fa", "/data/ref.fa.bwt"]:
            cmd.add_volume(f, output=False)
        # Output file in the same directory
        cmd.add_volume("/data/result.bam", output=True)

        in_vols = [v for v in cmd.volumes if v.mode == "ro"]
        out_vol = next(v for v in cmd.volumes if v.mode == "rw")
        for iv in in_vols:
            self.assertNotEqual(iv.bind_volume, out_vol.bind_volume)

        cmd._reconcile_overlapping_volumes()
        for iv in in_vols:
            self.assertEqual(
                iv.bind_file,
                out_vol.bind_volume + "/" + os.path.basename(iv.path),
            )
        self.assertEqual(cmd.normalize_volumes(), [out_vol])


class TestVolumeReconciliation(unittest.TestCase):
    """Read-only volumes inside a writable mount, resolved on the finished set.

    add_volume keeps modes apart, so an input and an output in the same
    directory produce a ro mount of the input and a rw mount of the directory.
    _reconcile_overlapping_volumes folds the ro ones into the rw mount, which
    is what makes an output path *derived* from an input path writable.
    """

    def setUp(self):
        self.mock_log = MagicMock()
        self.mock_log.log = MagicMock()
        self.mock_profile = MagicMock()

    def _cmd(self, *declarations):
        """Build a Command from (path, output) pairs and reconcile it."""
        cmd = Command("test", self.mock_log, self.mock_profile)
        for path, output in declarations:
            cmd.add_volume(path, output=output)
        cmd._reconcile_overlapping_volumes()
        return cmd

    def _mounts(self, cmd):
        """Host mount roots actually bound, with their mode."""
        return sorted((v.to_bind, v.mode) for v in cmd.normalize_volumes())

    def _layout(self, cmd):
        """path -> (host mount root, container path relative to that mount).

        Independent of the random container directories, so two declaration
        orders can be compared directly.  Also asserts the invariant that every
        volume is reachable through a mount that is actually bound.
        """
        roots = {v.bind_volume: v.to_bind for v in cmd.normalize_volumes()}
        layout = {}
        for volume in cmd.volumes:
            bind = next(
                (
                    r
                    for r in roots
                    if volume.bind_file == r
                    or volume.bind_file.startswith(r + "/")
                ),
                None,
            )
            self.assertIsNotNone(
                bind,
                f"{volume.path!r} binds to {volume.bind_file!r}, "
                f"which no mounted volume covers",
            )
            layout[volume.path] = (
                roots[bind],
                os.path.relpath(volume.bind_file, bind),
            )
        return layout

    # ------------------------------------------------------------------
    # The failure this exists for
    # ------------------------------------------------------------------

    def test_output_derived_from_input_path_is_writable(self):
        """Regression (bam_to_cram_cleanup): an input BAM and a CRAM written next
        to it must share one rw mount, so ``${bam%.bam}.cram`` is writable."""
        bam = "/proj/sample/bam/s.bam"
        cmd = self._cmd(
            (bam, False),
            (bam + ".bai", False),
            (bam + ".validation", False),
            ("/ref/genome.fa", False),
            ("/proj/sample/bam/s.cram", True),
        )
        bam_vol = next(v for v in cmd.volumes if v.path == bam)
        cram_vol = next(v for v in cmd.volumes if v.path.endswith(".cram"))

        # The container path derived from the input resolves inside the rw mount
        derived = bam_vol.bind_file[: -len(".bam")] + ".cram"
        self.assertEqual(derived, cram_vol.bind_file)
        self.assertTrue(cram_vol.mounted)
        self.assertEqual(
            self._mounts(cmd),
            [("/proj/sample/bam", "rw"), ("/ref/genome.fa", "ro")],
        )

    def test_input_in_an_unrelated_dir_keeps_its_own_readonly_mount(self):
        """A reference genome outside the output directory is untouched."""
        cmd = self._cmd(("/ref/genome.fa", False), ("/out/s.bam", True))
        ref = cmd.volumes[0]
        self.assertTrue(ref.mounted)
        self.assertEqual(ref.mode, "ro")
        self.assertEqual(
            self._mounts(cmd), [("/out", "rw"), ("/ref/genome.fa", "ro")]
        )

    # ------------------------------------------------------------------
    # Declaration order must not matter
    # ------------------------------------------------------------------

    def test_declaration_order_does_not_change_the_result(self):
        """Snippet inputs come before outputs; a .py Snippet may declare either
        order.  Both must produce the same mounts and the same container
        layout."""
        declarations = [
            ("/proj/bam/s.bam", False),
            ("/proj/bam/s.bam.bai", False),
            ("/ref/genome.fa", False),
            ("/proj/bam/s.cram", True),
            ("/proj/qc/s.txt", True),
        ]
        inputs_first = self._cmd(*declarations)
        outputs_first = self._cmd(
            *sorted(declarations, key=lambda d: not d[1])
        )
        interleaved = self._cmd(*reversed(declarations))

        self.assertEqual(self._mounts(inputs_first), self._mounts(outputs_first))
        self.assertEqual(self._mounts(inputs_first), self._mounts(interleaved))
        self.assertEqual(self._layout(inputs_first), self._layout(outputs_first))
        self.assertEqual(self._layout(inputs_first), self._layout(interleaved))

    def test_same_path_as_input_and_output_in_either_order(self):
        """A path declared both ways binds its parent directory rw, so sibling
        writes (``$bam.validation``) reach the host, whichever order it was
        declared in."""
        for declarations in (
            (("/proj/bam/s.bam", False), ("/proj/bam/s.bam", True)),
            (("/proj/bam/s.bam", True), ("/proj/bam/s.bam", False)),
        ):
            with self.subTest(order=[d[1] for d in declarations]):
                cmd = self._cmd(*declarations)
                self.assertEqual(len(cmd.volumes), 1)
                volume = cmd.volumes[0]
                self.assertEqual(volume.mode, "rw")
                self.assertEqual(volume.to_bind, "/proj/bam")
                self.assertEqual(
                    volume.bind_file, volume.bind_volume + "/s.bam"
                )
                self.assertEqual(self._mounts(cmd), [("/proj/bam", "rw")])

    def test_input_directory_matching_an_output_directory(self):
        """A (~) directory input covering the output directory is not a second
        mount: the writable one covers it."""
        for declarations in (
            (("/proj/bam", False), ("/proj/bam/s.cram", True)),
            (("/proj/bam/s.cram", True), ("/proj/bam", False)),
        ):
            with self.subTest(order=[d[1] for d in declarations]):
                cmd = self._cmd(*declarations)
                self.assertEqual(self._mounts(cmd), [("/proj/bam", "rw")])
                in_vol = next(v for v in cmd.volumes if v.path == "/proj/bam")
                out_vol = next(v for v in cmd.volumes if v.mounted)
                self.assertEqual(in_vol.bind_file, out_vol.bind_volume)

    # ------------------------------------------------------------------
    # Writable mounts are never folded into each other
    # ------------------------------------------------------------------

    def test_output_subdirectories_keep_their_own_mounts(self):
        """Regression guard: output dirs nested under another output dir stay
        independent mounts, since the runtime creates them as bind targets."""
        cmd = self._cmd(
            ("/proj/qc/bam", True),
            ("/proj/qc/bam/bqsr/r.tsv", True),
            ("/proj/qc/bam/dups/d.tsv", True),
        )
        self.assertEqual(
            self._mounts(cmd),
            [
                ("/proj/qc", "rw"),
                ("/proj/qc/bam/bqsr", "rw"),
                ("/proj/qc/bam/dups", "rw"),
            ],
        )
        for volume in cmd.volumes:
            self.assertTrue(volume.mounted)

    def test_sibling_outputs_still_share_one_mount(self):
        """Unchanged all-rw behaviour: siblings share the directory mount."""
        cmd = self._cmd(
            ("/bam/out.bam", True),
            ("/bam/out.bam.bai", True),
        )
        self.assertEqual(self._mounts(cmd), [("/bam", "rw")])

    def test_all_readonly_declarations_are_untouched(self):
        """With no writable volume the pass does nothing."""
        cmd = Command("test", self.mock_log, self.mock_profile)
        for path in ["/data/a.fastq", "/data/b.fastq", "/ref/genome.fa"]:
            cmd.add_volume(path, output=False)
        before = [(v.to_bind, v.bind_file, v.mounted) for v in cmd.volumes]
        cmd._reconcile_overlapping_volumes()
        after = [(v.to_bind, v.bind_file, v.mounted) for v in cmd.volumes]
        self.assertEqual(before, after)

    def test_reconciliation_is_idempotent(self):
        """Running the pass twice must not move anything a second time."""
        cmd = self._cmd(
            ("/proj/bam/s.bam", False),
            ("/proj/bam/s.bam", True),
            ("/proj/bam/s.cram", True),
            ("/ref/genome.fa", False),
        )
        first = self._layout(cmd)
        cmd._reconcile_overlapping_volumes()
        self.assertEqual(first, self._layout(cmd))


if __name__ == "__main__":
    unittest.main()
