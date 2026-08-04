"""Test Python snippet that skips result file validation."""


def requirements():
    """Get snippet requirements."""
    return {"ncpu": 1, "time": "00:01:00", "mem": "100mb"}


def results(argv):
    """Get expected results."""
    try:
        file = argv["--output"]
    except KeyError:
        file = argv["-o"]
    return {"out": file}


def check_results():
    """Skip result file validation for this snippet.

    This allows the snippet to succeed even if output files are not created,
    useful for re-run scenarios where intermediate steps are skipped.
    """
    return False


def friendly_name(argv):
    """Get friendly name for the snippet."""
    return "test_skip_check_results"


def add_parser(subparsers, module_name):
    """Add argument parser for the snippet."""
    return subparsers.add_parser(
        module_name,
        help="test snippet that skips result validation",
        add_help=False,
    )


def test_skip_check_results_py_args(parser, argv):
    """Parse arguments for the snippet."""
    parser.add_argument(
        "-i", "--input", dest="input", help="Input file", required=True
    )
    parser.add_argument(
        "-o",
        "--output",
        dest="output",
        help="Output file (will NOT be created)",
        required=True,
    )
    return parser.parse_args(argv)


def test_skip_check_results_py(subparsers, module_name, argv, profile, log):
    """Execute the snippet.

    This snippet reads input but intentionally doesn't create output.
    With check_results() returning False, this still succeeds.
    """
    args = test_skip_check_results_py_args(
        add_parser(subparsers, module_name), argv
    )

    # Read input but don't create output
    with open(args.input, "rt") as f:
        f.read()

    # Exit successfully without creating output file
