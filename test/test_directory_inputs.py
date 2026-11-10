"""A step may take a directory whose files the registry keys one by one."""

import unittest
from unittest import mock

from pype.pype_modules.queues.scaleway import StorageBackend


class TestDirectoryInputs(unittest.TestCase):
    def backend(self, entries):
        b = object.__new__(StorageBackend)
        b.log = mock.MagicMock()
        b._vol_ids, b._mounts, b._lower_dirs = [], [], []
        b._registry = mock.MagicMock()
        b._registry.get = lambda k: entries.get(k)
        b._registry.data = lambda: entries
        b._mountable_inputs = lambda m: list(m)
        b._manifest_add = lambda *a: None
        self.restored = []
        b._restore_or_reuse = lambda snap, *a: self.restored.append(snap) or snap
        return b

    def test_directory_resolves_to_the_snapshots_beneath_it(self):
        b = self.backend(
            {
                "/ref/genome/a.fna": {"snapshot_id": "s1"},
                "/ref/genome/a.fna.fai": {"snapshot_id": "s2"},
                "/ref/other/b": {"snapshot_id": "s3"},
            }
        )
        volumes = []
        b.prepare_inputs(["/ref/genome"], volumes)
        self.assertEqual(self.restored, ["s1", "s2"])
        self.assertEqual([v.path for v in volumes], ["/ref/genome"])

    def test_a_path_with_nothing_beneath_it_is_still_unregistered(self):
        b = self.backend({"/ref/genomeX/a": {"snapshot_id": "s1"}})
        volumes = []
        b.prepare_inputs(["/ref/genome"], volumes)
        self.assertEqual(self.restored, [])
        self.assertEqual(volumes, [])


if __name__ == "__main__":
    unittest.main()
