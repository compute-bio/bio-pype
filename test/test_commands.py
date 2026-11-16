"""Unit tests for pype.commands module.

Tests the main CLI entry point including:
- No implicit profile default (--profile always defaults to None; each
  module decides how strict to be about requiring one)
- Module loading and registration
- Command-line argument parsing
- Subcommand dispatching
- Error handling for missing/invalid inputs
"""

import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from pype.commands import main
from pype.exceptions import ProfileError


class TestMainProfileDetection(unittest.TestCase):
    """commands.py no longer resolves any default profile itself: --profile
    always defaults to None, whatever profiles happen to be configured. Each
    module (pipelines/run/snippets) decides on its own how strict to be."""

    @patch("pype.commands.get_modules")
    @patch("pype.commands.DefaultHelpParser")
    def test_profile_argument_defaults_to_none(
        self, mock_parser, mock_modules
    ):
        mock_parser_instance = MagicMock()
        mock_parser_instance.parse_known_args.return_value = (
            MagicMock(module=None, profile=None),
            [],
        )
        mock_parser.return_value = mock_parser_instance
        mock_modules.return_value = {}

        main()

        profile_call = next(
            call
            for call in mock_parser_instance.add_argument.call_args_list
            if "--profile" in call.args
        )
        self.assertIsNone(profile_call.kwargs["default"])


class TestMainArgumentParsing(unittest.TestCase):
    """Test command-line argument parsing."""

    @patch("pype.commands.get_modules")
    @patch("pype.commands.DefaultHelpParser")
    def test_no_module_specified(self, mock_parser, mock_modules):
        """Test behavior when no module is specified."""
        mock_parser_instance = MagicMock()
        mock_parser_instance.parse_known_args.return_value = (
            MagicMock(module=None, profile=None),
            [],
        )
        mock_parser.return_value = mock_parser_instance
        mock_modules.return_value = {}

        main()

        mock_parser_instance.print_help.assert_called_once()


class TestMainModuleDispatch(unittest.TestCase):
    """Test module loading and dispatching."""

    @patch("pype.commands.get_modules")
    @patch("pype.commands.DefaultHelpParser")
    def test_valid_module_dispatch(self, mock_parser, mock_modules):
        """Test that valid module is correctly dispatched, carrying whatever
        --profile value (including None) the user passed through untouched."""
        mock_module_func = MagicMock()
        mock_modules_dict = {"pipelines": mock_module_func}

        mock_parser_instance = MagicMock()
        mock_subparsers = MagicMock()
        mock_parser_instance.add_subparsers.return_value = mock_subparsers
        mock_parser_instance.parse_known_args.return_value = (
            MagicMock(module="pipelines", profile="hg38"),
            ["arg1", "arg2"],
        )
        mock_parser.return_value = mock_parser_instance
        mock_modules.return_value = mock_modules_dict

        main()

        mock_module_func.assert_called_once_with(
            mock_subparsers, "pipelines", ["arg1", "arg2"], "hg38"
        )

    @patch("pype.commands.get_modules")
    @patch("pype.commands.DefaultHelpParser")
    def test_invalid_module(self, mock_parser, mock_modules):
        """Test handling of invalid module name."""
        mock_parser_instance = MagicMock()
        mock_parser_instance.parse_known_args.return_value = (
            MagicMock(module="nonexistent", profile=None),
            [],
        )
        mock_parser_instance.parse_args.return_value = MagicMock()
        mock_parser.return_value = mock_parser_instance
        mock_modules.return_value = {"pipelines": MagicMock()}

        main()

        mock_parser_instance.parse_args.assert_called_once()


class TestMainIntegration(unittest.TestCase):
    """Integration tests for main() with mocked components."""

    @patch("pype.commands.get_modules")
    @patch("pype.commands.DefaultHelpParser")
    def test_version_info_in_parser(self, mock_parser, mock_modules):
        """Test that version info is included in parser epilog."""
        mock_parser_instance = MagicMock()
        mock_parser_instance.parse_known_args.return_value = (
            MagicMock(module=None, profile=None),
            [],
        )
        mock_parser.return_value = mock_parser_instance
        mock_modules.return_value = {}

        main()

        call_kwargs = mock_parser.call_args[1]
        self.assertIn("epilog", call_kwargs)
        self.assertIn("version", call_kwargs["epilog"].lower())


class TestProfileErrorHandling(unittest.TestCase):
    """commands.py itself no longer raises ProfileError: profile resolution
    (and the loud failure on an ambiguous/missing one) now happens inside
    the dispatched module, see test_profile_resolution.py. What's left to
    verify here is only that main() still reports a PypeError raised by a
    dispatched module as a clean message, not a traceback."""

    @patch("pype.commands.get_modules")
    @patch("pype.commands.DefaultHelpParser")
    def test_pype_error_is_reported_without_traceback(
        self, mock_parser, mock_modules
    ):
        """main() turns a PypeError into a message and a non-zero exit.

        The traceback is noise for anyone who is not debugging bio_pype
        itself; PYPE_TRACEBACK restores it.
        """

        def raising_module(*args):
            raise ProfileError("no profile available (available: none)")

        mock_parser_instance = MagicMock()
        mock_parser_instance.parse_known_args.return_value = (
            MagicMock(module="pipelines", profile=None),
            [],
        )
        mock_parser.return_value = mock_parser_instance
        mock_modules.return_value = {"pipelines": raising_module}

        stderr = StringIO()
        # Pinned: a developer with PYPE_TRACEBACK=1 in their own config would
        # otherwise get the traceback this test says is not shown.
        with patch("sys.stderr", stderr), patch(
            "pype.commands.PYPE_TRACEBACK", False
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(1, caught.exception.code)
        self.assertIn("no profile available", stderr.getvalue())
        self.assertIn("PYPE_TRACEBACK", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
