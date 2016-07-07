import unittest
import sys
import os
import argparse
test_profiles = 'test/data/profiles'
test_snippets = 'test/data/snippets'
test_pipelines = 'test/data/pipelines'
os.environ['PYPE_PROFILES'] = test_profiles
os.environ['PYPE_SNIPPETS'] = test_snippets
os.environ['PYPE_PIPELINES'] = test_pipelines
from pype.modules import pipelines

try:
    from cStringIO import StringIO
except:
    try:
        from StringIO import StringIO
    except:
        from io import StringIO


class TestPipelines(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog='pype', description='Test')
        self.subparsers = self.parser.add_subparsers(dest='modules')

    def test_get_pipelines(self):
        pip_dict = pipelines.get_pipelines({})
        self.assertEqual(type(pip_dict), dict)
        self.assertEqual(pip_dict['rev_compl_low_fa'].info[
                         'description'], 'Reverse Complement Lower case a fasta')

    def test_pipelines(self):
        input_fa = 'test/data/files/input.fa'
        rev_fa = 'test/data/tmp/rev.fa'
        compl_fa = 'test/data/tmp/rev_comp.fa'
        out_fa = 'test/data/tmp/rev_comp_low.fa'
        pipelines.pipelines(None, self.subparsers, None, [
            '--queue', 'none', 'rev_compl_low_fa',
            '--input_fa', input_fa, '--reverse_fa', rev_fa,
            '--complement_fa', compl_fa, '--output', out_fa], None)
        with open(input_fa, 'rt') as orig_fa, open(rev_fa, 'rt') as orig_rev_fa, \
                open(compl_fa, 'rt') as orig_rev_compl_fa, open(out_fa, 'rt') as orig_rev_compl_low_fa:
            orig_entries = []
            rev_entries = []
            compl_entries = []
            low_entries = []
            for line in orig_fa:
                if line.startswith('>'):
                    orig_entries.append(line.rstrip())
            for line in orig_rev_fa:
                if line.startswith('>'):
                    rev_entries.append(line.rstrip())
            for line in orig_rev_compl_fa:
                if line.startswith('>'):
                    compl_entries.append(line.rstrip())
            for line in orig_rev_compl_low_fa:
                if line.startswith('>'):
                    low_entries.append(line.rstrip())
        self.assertEqual("%s reverse" % orig_entries[0], rev_entries[0])
        self.assertEqual("%s reverse complement" %
                         orig_entries[1], compl_entries[1])
        self.assertEqual("%s reverse complement lowered" %
                         orig_entries[0], low_entries[0])

    def tearDown(self):
        sys.stdout = self.held

if __name__ == '__main__':
    unittest.main()
