import unittest
import sys
import os
import argparse
test_profiles = 'test/data/profiles'
os.environ['PYPE_PROFILES'] = test_profiles
from pype.modules import profiles

try:
    from cStringIO import StringIO
except:
    try:
        from StringIO import StringIO
    except:
        from io import StringIO


class TestProfiles(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog='pype', description='Test')
        self.subparsers = self.parser.add_subparsers(dest='modules')


    def test_get_profiles(self):
        profs = profiles.get_profiles({})
        self.assertEqual(profs['test'].info['description'], 'Test Profile')
        self.assertEqual(profs['test'].__name__, "test")
        self.assertTrue(isinstance(profs['test'], profiles.Profile))

    def test_profiles(self):
        profiles.profiles(None, self.subparsers, None, ['test'], None)
        self.assertEqual(sys.stdout.getvalue()[0:17], "Name       : test")

    def tearDown(self):
        sys.stdout = self.held

if __name__ == '__main__':
    unittest.main()
