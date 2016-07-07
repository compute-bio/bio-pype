import unittest
import sys
import os
import argparse
from pype import misc, modules

try:
    from cStringIO import StringIO
except:
    try:
        from StringIO import StringIO
    except:
        from io import StringIO


class TestMisc(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog='pype', description='Test')
        self.subparsers = self.parser.add_subparsers(dest='modules')
        test_snippets = 'test/data/snippets'
        test_profiles = 'test/data/profiles'
        test_pipelines = 'test/data/pipelines'
        os.environ['PYPE_SNIPPETS'] = test_snippets
        os.environ['PYPE_PROFILES'] = test_profiles
        os.environ['PYPE_PIPELINES'] = test_pipelines
        #self.modules = get_modules(pype.modules, self.subparsers, {})

    def test_generate_uid(self):
        n = 10000
        uid_list = [misc.generate_uid() for rnd in xrange(n)]
        self.assertEqual(len(set(uid_list)), n)

    def test_package_modules(self):
        mods = misc.package_modules(modules)
        self.assertEqual(len(mods), 3)
        self.assertEqual(type(mods), set)
        self.assertTrue('pype.modules.snippets' in mods)

    def test_package_files(self):
        files = misc.package_files(modules, '.py')
        self.assertEqual(len(files), 4)
        self.assertEqual(type(files), set)
        init_file = '%s/pype/modules/__init__.py' % os.getcwd()
        self.assertTrue(init_file in files)

    def test_get_modules(self):
        mods = misc.get_modules(modules, self.subparsers, {})
        a = 'Unit'
        b = 'Test'
        mods['snippets'](self.parser, self.subparsers, '', [
            'test', '--test', b, '-o', a], 'default')
        self.assertEqual(sys.stdout.getvalue(), '%s %s\n' % (a, b))

    def test_get_modules_names(self):
        names = misc.get_modules_names(modules)
        self.assertEqual(len(names), 3)
        self.assertEqual(type(names), list)
        self.assertTrue('profiles' in names)
        self.assertTrue('snippets' in names)
        self.assertTrue('pipelines' in names)

    def test_get_modules_method(self):
        method = misc.get_module_method(modules, 'snippets', 'random')
        self.assertFalse(hasattr(method, '__call__'))
        self.assertTrue(method == None)
        method = misc.get_module_method(modules, 'snippets', 'add_parser')
        self.assertTrue(hasattr(method, '__call__'))

    def tearDown(self):
        sys.stdout = self.held

if __name__ == '__main__':
    unittest.main()
