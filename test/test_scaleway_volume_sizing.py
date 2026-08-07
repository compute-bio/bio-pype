"""Staging volumes are sized for a filesystem, not for a byte total.

A SIF file and a conda env prefix are the same number of bytes and nothing
like the same number of blocks. Sizing on apparent size alone worked for the
first and overflowed for the second: a 1.21 GiB env did not fit the 1.4 GiB
volume it was given, because ext4 charges a 5% root reserve, a journal, and a
full 4 KiB block for each of 14531 entries. These tests pin the arithmetic.
"""

import os
import tempfile
import unittest
from pathlib import Path

from pype.pype_modules.queues.scaleway import (
    _EXT4_JOURNAL_BYTES,
    _tree_footprint,
    _volume_inodes,
    _volume_size,
)


class TestTreeFootprint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_a_single_file_is_one_entry(self):
        f = self.root / "image.sif"
        f.write_bytes(b"x" * 4096)
        self.assertEqual(_tree_footprint(f), (4096, 1))

    def test_directories_count_as_entries_but_carry_no_data(self):
        (self.root / "lib").mkdir()
        (self.root / "lib" / "libfoo.so").write_bytes(b"y" * 100)
        # root + lib + libfoo.so
        self.assertEqual(_tree_footprint(self.root), (100, 3))

    def test_symlinks_cost_an_inode_and_nothing_else(self):
        """Valid only while stage_program copies with symlinks=True."""
        target = self.root / "libfoo.so.1.2"
        target.write_bytes(b"z" * 1000)
        os.symlink(target, self.root / "libfoo.so")
        data, entries = _tree_footprint(self.root)
        # The link is counted, but its target's bytes are not counted twice.
        self.assertEqual(data, 1000)
        self.assertEqual(entries, 3)

    def test_a_symlink_given_as_the_root_is_sized_by_its_target(self):
        """That path copies with copy2, which follows the link."""
        target = self.root / "image.sif"
        target.write_bytes(b"s" * 2048)
        link = self.root / "latest.sif"
        os.symlink(target, link)
        self.assertEqual(_tree_footprint(link), (2048, 1))

    def test_a_broken_symlink_does_not_raise(self):
        os.symlink(self.root / "gone", self.root / "dangling")
        data, entries = _tree_footprint(self.root)
        self.assertEqual(data, 0)
        self.assertEqual(entries, 2)


class TestVolumeSize(unittest.TestCase):
    def test_the_env_that_overflowed_now_fits(self):
        """The observed failure: 1.21 GiB apparent over 14531 entries.

        The old sizing (data * 1.15) gave 1.46 GiB, of which the root reserve,
        journal and block rounding left nothing. What has to hold is that the
        data plus its block rounding fits with the journal and inode table
        already subtracted.
        """
        data, entries = int(1.21 * 1024**3), 14531
        size = _volume_size(data, entries)
        inode_table = (size // 16384) * 256
        usable = size - _EXT4_JOURNAL_BYTES - inode_table
        needed = data + entries * 4096
        self.assertGreater(usable, needed)

    def test_many_small_files_are_charged_a_block_each(self):
        """Same bytes, 100k more entries: ~400 MB more volume.

        Sized above the 1 GB floor, which would otherwise absorb the whole
        difference and make the comparison meaningless.
        """
        data = 2 * 1024**3
        few = _volume_size(data, entries=1)
        many = _volume_size(data, entries=100_000)
        self.assertGreater(many - few, 100_000 * 4096 * 0.9)

    def test_the_scaleway_floor_still_applies(self):
        self.assertEqual(_volume_size(0, entries=1), 1_000_000_000)


class TestVolumeInodes(unittest.TestCase):
    def test_a_normal_tree_keeps_the_mkfs_default(self):
        entries = 14531
        size = _volume_size(int(1.21 * 1024**3), entries)
        self.assertIsNone(_volume_inodes(entries, size))

    def test_a_tree_of_tiny_files_raises_the_count(self):
        """Where the default ratio would run out of inodes before blocks."""
        entries = 200_000
        size = _volume_size(200_000 * 1024, entries)
        inodes = _volume_inodes(entries, size)
        self.assertIsNotNone(inodes)
        self.assertGreater(inodes, entries)
        self.assertGreater(inodes, size // 16384)

    def test_it_never_lowers_the_count(self):
        """Asking for fewer than the default saves little and caps the volume."""
        for entries in (1, 10, 1000, 50_000, 500_000):
            size = _volume_size(entries * 512, entries)
            inodes = _volume_inodes(entries, size)
            if inodes is not None:
                self.assertGreater(inodes, size // 16384)


if __name__ == "__main__":
    unittest.main()
