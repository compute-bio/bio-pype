import unittest
import sys
import os
import argparse
from pype.misc import get_modules
import pype.modules

try:
    from cStringIO import StringIO
except:
    try:
        from StringIO import StringIO
    except:
        from io import StringIO


class TestModules(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog='pype', description='Test')
        self.subparsers = self.parser.add_subparsers(dest='modules')

    def test_snippets(self):
        test_snippets = 'test/data/snippets'
        os.environ['PYPE_SNIPPETS'] = test_snippets
        modules = get_modules(pype.modules, self.subparsers, {})
        modules['snippets'](self.parser, self.subparsers, 'snippets', [
                            'test', '--test', 'World'], 'default')
        self.assertEqual(sys.stdout.getvalue(), "Hello World\n")
        modules['snippets'](self.parser, self.subparsers, 'snippets', [
                            'test', '--test', 'mate', '-o', 'Cheers'], 'default')
        self.assertEqual(sys.stdout.getvalue(), "Hello World\nCheers mate\n")

    def test_profiles(self):
        test_profiles = 'test/data/profiles'
        os.environ['PYPE_PROFILES'] = test_profiles
        modules = get_modules(pype.modules, self.subparsers, {})
        modules['profiles'](self.parser, self.subparsers,
                            'profiles', ['test'], 'default')
        self.assertEqual(sys.stdout.getvalue(), "Name       : test\nDescription: Test Profile\nDate       : 14/03/2016\nFiles      :\n\tID: genome_fa_gz\n\t\tpath: /abs/path/to/fasta.fa.gz\n\tID: genome_fa\n\t\tpath: /abs/path/to/fasta.fa\nPrograms   :\n\tID: samtools_1\n\t\tname: samtools\n\t\tversion: 1.2\n\tID: samtools_0\n\t\tname: samtools\n\t\tversion: 0.1.19\n\tID: bwa\n\t\tname: bwa\n\t\tversion: 0.7.10\n\tID: start\n\t\tname: star\n\t\tversion: 2.5.1b\nFile Path  : /Users/francesco/src/cpm_pypeline/test/data/profiles/test.yaml\n")

    def tearDown(self):
        sys.stdout = self.held

if __name__ == '__main__':
    unittest.main()
