##
# cSpell:word pype

import unittest
import sys
import os
import argparse
from pype.modules import snippets
from pype.misc import generate_uid


try:
    from cStringIO import StringIO
except ModuleNotFoundError:
    try:
        from StringIO import StringIO
    except ModuleNotFoundError:
        from io import StringIO


class TestSnippets(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog='pype', description='Test')
        self.subparsers = self.parser.add_subparsers(dest='modules')

    def test_snippets(self):
        a = generate_uid()
        b = generate_uid()
        snippets.snippets(self.subparsers, None, [
            '--log', 'test/data/tmp', 'test_base', '--test', a], 'test_path')
        self.assertEqual(sys.stdout.getvalue(), 'Hello %s\n' % a)
        snippets.snippets(self.subparsers, 'test_base', [
            '--log', 'test/data/tmp', 'test_base', '--test', b, '-o', a], 'test_path')
        self.assertEqual(sys.stdout.getvalue(),
                         'Hello %s\n%s %s\n' % (a, a, b))

    def test_friendly_name(self):
        friendly_name = snippets.PYPE_SNIPPETS_MODULES[
            'reverse_fa'].friendly_name({'--input': 'test_file.txt'})
        self.assertEqual(friendly_name, 'reverse_fa_test_file')

    def tearDown(self):
        sys.stdout = self.held


if __name__ == '__main__':
    unittest.main()
