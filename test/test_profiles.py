##
# cSpell:word pype


import sys
import unittest
from io import StringIO

from pype import argparse
from pype.modules import profiles
from pype.utils.profiles import Profile, get_profiles


class TestProfiles(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")

    def test_get_profiles(self):
        profs = get_profiles({})
        self.assertEqual(profs["test_path"].info["description"], "Test Profile")
        self.assertEqual(profs["test_path"].__name__, "test_path")
        self.assertTrue(isinstance(profs["test_path"], Profile))

    def test_profiles(self):
        profiles.profiles(
            self.subparsers, None, ["info", "-p", "test_path"], None
        )
        self.assertEqual(sys.stdout.getvalue()[0:22], "Name       : test_path")

    def tearDown(self):
        sys.stdout = self.held


if __name__ == "__main__":
    unittest.main()


class TestSpecArgsAndBools(unittest.TestCase):

    def test_bool_survives_normalize(self):
        from pype.utils.pipeline import arg_dict_to_str, normalize_arguments

        norm = normalize_arguments({"--flag": True, "--off": False, "--n": 3})
        self.assertEqual([a["pipeline_arg"] for a in norm], [True, False, "3"])
        self.assertEqual(
            arg_dict_to_str({a["prefix"]: a["pipeline_arg"] for a in norm}, []),
            ["--flag", "--n", "3"],
        )

    def test_self_referencing_variable_is_an_input(self):
        import tempfile

        from pype.utils.profiles import ProfileSpec

        spec_yaml = (
            "files:\n  f:\n    build:\n      snippet: s\n      args:\n"
            "        --x: '%(foo)s'\n        --y: '%(bar)s'\n"
            "        --z: '%(baz)s'\n    target:\n      results_key: k\n"
            "variables:\n  foo: '%(foo)s'\n  bar: fixed\n  baz: '%(foo)s/y'\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".yaml.spec") as fh:
            fh.write(spec_yaml)
            fh.flush()
            spec = ProfileSpec(fh.name, "t")
        self.assertEqual(spec.user_arguments(), ["foo"])
