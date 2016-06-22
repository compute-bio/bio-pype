from pype import __config__
from pype.misc import get_modules

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='Snippets', add_help=False)


def snippets_args(parser, subparsers, argv, profile):
    lastparsers = parser.add_subparsers(dest='snippet')
    snippets = get_modules(PYPE_SNIPPETS, lastparsers, {})
    args, extra = parser.parse_known_args(argv)
    try:
        used_snippet = args.snippet
        if used_snippet in snippets.keys():
            snippets[used_snippet](parser, lastparsers,
                                   used_snippet, extra, profile)
        else:
            if args.snippet == None:
                return parser.print_help()
            else:
                return parser.parse_args(args)
    except IndexError:
        return parser.print_help()


def snippets(parser, subparsers, module_name, argv, profile):
    args = snippets_args(add_parser(subparsers, module_name),
                         subparsers, argv, profile)
