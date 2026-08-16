"""A snippet's inputs are sized against the backend, not just the filesystem.

Inputs are measured *after* the snippet runs, because input_manifest.json only
exists by then. On a backend that moves data elsewhere, that is too late: the
overlay is torn down and every input lives inside a snapshot, so `Path.is_file`
answers False and the input silently contributes zero.

That happened on a real 20-step Scaleway run. Every step recorded
`input_size_bytes: 0` while outputs were counted correctly through
`check_outputs`, so the run reported 0.39 GB processed instead of 1.14 GB and
an SCI of 14.41 gCO2/GB against the 1.31 the same pipeline produced locally.
Nothing in the log said anything was missing.
"""

import tempfile
import types
import unittest
from pathlib import Path

from pype.modules.snippets import compute_input_size
from pype.utils.overlay import DirectStorageBackend


class RecordingBackend:
    """A backend that knows sizes for paths not on this filesystem.

    Stands in for the Scaleway one, whose `recorded_sizes` reads them out of
    the snapshot registry where `harvest` wrote them.
    """

    def __init__(self, sizes):
        self._sizes = sizes
        self.asked = None

    def recorded_sizes(self, paths):
        self.asked = list(paths)
        return {p: s for p, s in self._sizes.items() if p in paths}


class InputSizeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.warnings = []
        logger = types.SimpleNamespace(
            warning=self.warnings.append,
            info=lambda *a: None,
            debug=lambda *a: None,
            error=lambda *a: None,
        )
        self.log = types.SimpleNamespace(log=logger)

    def file(self, name, size):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        return str(p)


class TestTheSnapshotBackedCase(InputSizeTestCase):
    def test_an_input_that_is_gone_is_sized_from_what_the_backend_recorded(
        self,
    ):
        """The bug: this path is real, but only inside a snapshot."""
        missing = "/data/raw_chunks/chunk_000.mp4"
        manifest = {"inputs": [missing], "outputs": []}
        backend = RecordingBackend({missing: 5_000_000})
        self.assertEqual(
            compute_input_size(manifest, self.log, backend), 5_000_000
        )
        self.assertEqual(self.warnings, [])

    def test_an_input_nobody_can_size_is_reported_not_silently_zero(self):
        manifest = {"inputs": ["/data/vanished.bam"], "outputs": []}
        total = compute_input_size(manifest, self.log, RecordingBackend({}))
        self.assertEqual(total, 0)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("/data/vanished.bam", self.warnings[0])
        self.assertIn("SCI", self.warnings[0])

    def test_the_backend_is_asked_only_about_genuine_external_inputs(self):
        """An input this run produced is excluded before the backend is asked.

        Otherwise the intermediate exclusion would be defeated by the very
        lookup that makes snapshot-backed inputs measurable.
        """
        produced = "/data/step1_out.bam"
        external = "/data/reference.fa"
        manifest = {
            "inputs": [produced, external],
            "outputs": [produced],
        }
        backend = RecordingBackend({produced: 999, external: 100})
        total = compute_input_size(manifest, self.log, backend)
        self.assertEqual(backend.asked, [external])
        self.assertEqual(total, 100)

    def test_a_real_file_still_wins_when_the_backend_knows_nothing(self):
        """Genuinely external inputs are on the worker's disk, not a snapshot."""
        real = self.file("models/yolov8m.onnx", 2048)
        manifest = {"inputs": [real], "outputs": []}
        total = compute_input_size(manifest, self.log, RecordingBackend({}))
        self.assertEqual(total, 2048)
        self.assertEqual(self.warnings, [])


class TestTheLocalCaseIsUnchanged(InputSizeTestCase):
    """Direct and overlay backends record nothing; stat stays authoritative."""

    def test_a_direct_backend_records_nothing(self):
        backend = DirectStorageBackend(self.log)
        self.assertEqual(backend.recorded_sizes(["/anything"]), {})

    def test_files_are_summed_through_the_filesystem(self):
        a = self.file("a.bam", 100)
        b = self.file("b.bam", 250)
        manifest = {"inputs": [a, b], "outputs": []}
        total = compute_input_size(
            manifest, self.log, DirectStorageBackend(self.log)
        )
        self.assertEqual(total, 350)

    def test_a_directory_input_is_walked(self):
        self.file("chunks/one.mp4", 10)
        self.file("chunks/two.mp4", 20)
        manifest = {"inputs": [str(self.root / "chunks")], "outputs": []}
        total = compute_input_size(
            manifest, self.log, DirectStorageBackend(self.log)
        )
        self.assertEqual(total, 30)

    def test_an_input_written_back_into_an_output_directory_is_excluded(self):
        odir = self.root / "results"
        self.file("results/kept.txt", 10)
        manifest = {
            "inputs": [str(odir)],
            "outputs": [str(odir)],
        }
        self.assertEqual(
            compute_input_size(
                manifest, self.log, DirectStorageBackend(self.log)
            ),
            0,
        )

    def test_no_backend_at_all_still_works(self):
        """compute_input_size predates the backend argument; keep it optional."""
        a = self.file("a.bam", 64)
        manifest = {"inputs": [a], "outputs": []}
        self.assertEqual(compute_input_size(manifest, self.log), 64)

    def test_an_empty_manifest_is_zero_and_quiet(self):
        self.assertEqual(compute_input_size(None, self.log), 0)
        self.assertEqual(compute_input_size({}, self.log), 0)
        self.assertEqual(self.warnings, [])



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
