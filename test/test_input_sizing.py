"""A snippet's input size is what it is handed before it runs.

Each input is sized by Command.add_input when it is declared, before its
command runs, because that is the only figure a prediction can know in
advance. Profile files are recorded apart as reference data, and what one
chunk hands the next is not recorded at all.

The rule this replaced dropped any input under a declared output directory.
A pipeline routinely shares one folder between steps (delly calls and delly
filter), so a real input sized as a few bytes against hundreds of MB out.
"""

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from pype.modules.snippets import compute_input_size
from pype.process import Command
from pype.utils.snippets import ChunksCommands, CodeChunk


class RecordingBackend:
    """A backend that knows sizes for paths not on this filesystem.

    Stands in for the Scaleway one, whose `recorded_sizes` reads them out of
    the snapshot registry where `harvest` wrote them.
    """

    def __init__(self, sizes):
        self._sizes = sizes

    def recorded_sizes(self, paths):
        return {p: s for p, s in self._sizes.items() if p in paths}


class InputSizeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "log").mkdir()
        self.warnings = []
        logger = types.SimpleNamespace(
            warning=self.warnings.append,
            info=lambda *a: None,
            debug=lambda *a: None,
            error=lambda *a: None,
        )
        self.log = types.SimpleNamespace(
            log=logger, __path__=str(self.root / "log")
        )
        self.profile = types.SimpleNamespace(files={})

    def file(self, name, size):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        return str(p)

    def command(self):
        return Command("true", self.log, self.profile, "c")

    def sizes(self):
        manifest = json.loads((self.root / "log/input_manifest.json").read_text())
        return compute_input_size(manifest)


class TestDeclaredInputs(InputSizeTestCase):
    def test_an_upstream_file_in_a_shared_output_dir_counts(self):
        """The delly case: inputs live in the folder the step writes to."""
        a = self.file("calls/DEL.bcf", 100)
        b = self.file("calls/DUP.bcf", 200)
        cmd = self.command()
        cmd.add_output(str(self.root / "calls"))
        cmd.add_input(a)
        cmd.add_input(b)
        self.assertEqual(self.sizes(), (300, 0))

    def test_an_intermediate_is_mounted_but_not_counted(self):
        merged = self.file("calls/merged.bcf", 999)
        cmd = self.command()
        cmd.add_input(merged, "recursive", intermediate=True)
        self.assertIn(merged, cmd.inputs)
        self.assertFalse((self.root / "log/input_manifest.json").exists())

    def test_size_is_taken_at_declaration_not_after_the_run(self):
        a = self.file("in.bam", 100)
        self.command().add_input(a)
        Path(a).write_bytes(b"x" * 5000)
        self.assertEqual(self.sizes(), (100, 0))

    def test_a_directory_input_is_walked(self):
        self.file("chunks/one.mp4", 10)
        self.file("chunks/two.mp4", 20)
        self.command().add_input(str(self.root / "chunks"))
        self.assertEqual(self.sizes(), (30, 0))

    def test_a_snapshot_backed_input_is_sized_by_the_backend(self):
        cmd = self.command()
        cmd.backend = RecordingBackend({"/data/a.bam": 5_000_000})
        cmd.add_input("/data/a.bam")
        self.assertEqual(self.sizes(), (5_000_000, 0))
        self.assertEqual(self.warnings, [])

    def test_an_input_nobody_can_size_is_reported_not_silently_zero(self):
        cmd = self.command()
        cmd.backend = RecordingBackend({})
        cmd.add_input("/data/gone.bam")
        self.assertEqual(self.sizes(), (0, 0))
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("/data/gone.bam", self.warnings[0])

    def test_an_empty_glob_warns(self):
        self.command().add_input(str(self.root / "nothing"), "recursive")
        self.assertEqual(len(self.warnings), 1)

    def test_an_empty_manifest_is_zero(self):
        self.assertEqual(compute_input_size(None), (0, 0))
        self.assertEqual(compute_input_size({}), (0, 0))


class TestReferenceFiles(InputSizeTestCase):
    """Profile files are split out by path, however the snippet declared them."""

    def setUp(self):
        super().setUp()
        self.genome = self.file("ref/genome.fa", 1000)
        self.file("ref/genome.fa.fai", 10)
        self.file("ref/genome.dict", 5)
        self.file("vep/cache/a.idx", 50)
        self.profile.files = {
            "genome_fa": self.genome,
            "vep_cache": str(self.root / "vep"),
            "unset": "",
        }
        self.bam = self.file("sample/t.bam", 300)

    def test_the_file_and_its_companions_are_reference(self):
        cmd = self.command()
        cmd.add_input(self.genome, "recursive")  # .fa and .fa.fai
        cmd.add_input(str(self.root / "ref/genome.dict"))
        cmd.add_input(self.bam)
        self.assertEqual(self.sizes(), (300, 1015))

    def test_the_folder_holding_a_profile_file_is_reference(self):
        self.command().add_input(str(self.root / "ref"))
        self.assertEqual(self.sizes(), (0, 1015))

    def test_a_file_inside_a_profile_directory_is_reference(self):
        self.command().add_input(str(self.root / "vep/cache/a.idx"))
        self.assertEqual(self.sizes(), (0, 50))


class TestMarkdownChunks(unittest.TestCase):
    """An md input taken from a results_* key is an intermediate."""

    def chunk(self, header, args):
        chunk = CodeChunk.__new__(CodeChunk)
        chunk.io_header = header
        chunk.set_io(args)
        return chunk

    def test_results_keys_are_marked_and_passed_as_intermediate(self):
        chunk = self.chunk(
            ["_input_: results_merged* samplesfile", "_output_: output"],
            {
                "results_merged": "/o/merged.bcf",
                "samplesfile": "/s.tsv",
                "output": "/o",
            },
        )
        chunk.id = "c"
        owner = types.SimpleNamespace(commands={"c": mock.Mock()}, log=mock.Mock())
        ChunksCommands.bind_io(owner, chunk, set())
        cmd = owner.commands["c"]
        cmd.add_input.assert_any_call("/o/merged.bcf", "recursive", True)
        cmd.add_input.assert_any_call("/s.tsv", intermediate=False)

    def test_unset_optional_arguments_bind_nothing(self):
        """An optional file left unset is not bound, in any wildcard form.
        Bound, it became "--volume=:/...:ro" (docker refuses the run) or a
        mount of a file named None; first fixed in f82d467."""
        chunk = self.chunk(
            ["_input_: r1 r2 adapters* ref~ known.. batch", "_output_: out qc"],
            {
                "r1": "/d/r1.fq",
                "r2": None,  # argparse default of an optional argument
                "adapters": "",  # given empty
                "ref": "None",  # an unset batch item, as the command line has it
                "known": None,
                "batch": ["/d/a.fq", "None"],
                "out": "/o",
                "qc": None,
            },
        )
        chunk.id = "c"
        owner = types.SimpleNamespace(commands={"c": mock.Mock()}, log=mock.Mock())
        ChunksCommands.bind_io(owner, chunk, set())
        cmd = owner.commands["c"]
        bound = [c.args[0] for c in cmd.add_input.call_args_list]
        self.assertEqual(bound, ["/d/r1.fq", "/d/a.fq"])
        self.assertEqual([c.args[0] for c in cmd.add_output.call_args_list], ["/o"])


class TestTheRegistryCarriesTheSize(unittest.TestCase):
    """Sizes are recorded at harvest and read back with no I/O.

    This is the half that makes the fix cheap: re-resolving an input through
    check_outputs would restore and attach a volume per snippet purely to
    measure something, which on a cloud queue costs money and minutes.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        from pype.pype_modules.queues.scaleway import SnapshotRegistry

        self.registry = SnapshotRegistry(
            Path(self.tmp.name) / "snapshot_registry.json"
        )

    def backend(self):
        """A StorageBackend with only the registry wired up.

        recorded_sizes touches nothing else, which is the property under test.
        """
        from pype.pype_modules.queues.scaleway import StorageBackend

        backend = StorageBackend.__new__(StorageBackend)
        backend._registry = self.registry
        return backend

    def test_a_size_survives_the_round_trip(self):
        self.registry.put("/data/a.bam", "snap-1", "data/a.bam", size_bytes=42)
        self.assertEqual(
            self.backend().recorded_sizes(["/data/a.bam"]), {"/data/a.bam": 42}
        )

    def test_an_entry_written_before_sizes_existed_is_absent_not_zero(self):
        """The caller must tell 'not known here' from 'empty'."""
        self.registry.put("/data/old.bam", "snap-1", "data/old.bam")
        self.assertEqual(self.backend().recorded_sizes(["/data/old.bam"]), {})

    def test_a_directory_sums_the_entries_beneath_it(self):
        """The registry keys files; a snippet may declare the directory."""
        for i, size in enumerate((10, 20, 30)):
            self.registry.put(
                f"/data/chunks/c{i}.mp4",
                "snap-1",
                f"data/chunks/c{i}.mp4",
                size_bytes=size,
            )
        self.assertEqual(
            self.backend().recorded_sizes(["/data/chunks"]),
            {"/data/chunks": 60},
        )

    def test_a_directory_with_one_unsized_entry_reports_nothing(self):
        """A partial sum is worse than no answer: it looks authoritative."""
        self.registry.put("/d/a", "snap-1", "d/a", size_bytes=10)
        self.registry.put("/d/b", "snap-1", "d/b")
        self.assertEqual(self.backend().recorded_sizes(["/d"]), {})

    def test_an_unknown_path_is_absent(self):
        self.assertEqual(self.backend().recorded_sizes(["/nowhere"]), {})


if __name__ == "__main__":
    unittest.main()
