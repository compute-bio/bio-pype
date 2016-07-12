import argparse


def requirements():
    return({'ncpu': 1, 'time': '00:01:00'})


def results(argv):
    return(['/Users/lgq442/rep_bias_norm.pdf'])


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='test_snippets', add_help=False)


def test_args(parser, subparsers, argv):
    parser.add_argument('--test', dest='test',
                        help='Test metavar', required=True)
    parser.add_argument('-o', dest='opt', type=str,
                        help='test option')
    return parser.parse_args(argv)


def test(parser, subparsers, module_name, argv, profile, log):
    args = test_args(add_parser(subparsers, module_name), subparsers, argv)
    if args.opt:
        greetings = args.opt
    else:
        greetings = 'Hello'
    print(" ".join(map(str, [greetings, args.test])))
