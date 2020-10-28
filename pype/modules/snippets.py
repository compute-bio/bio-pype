##
# cSpell:word pype

import os
from pype.misc import package_modules
from pype.modules.profiles import get_profiles
from pype.logger import PypeLogger
from pype.utils.snippets import Snippet

from pype.__config__ import PYPE_SNIPPETS


def snippets_modules_list(snippets_dict):
    snippets_modules = package_modules(PYPE_SNIPPETS)
    for snippets_module in sorted(snippets_modules):
        snippet_name = snippets_module.split('.')[-1]
        snippet_i = Snippet(
            PYPE_SNIPPETS, snippet_name, snippets_module)
        snippets_dict[snippet_name] = snippet_i
    return(snippets_dict)


PYPE_SNIPPETS_MODULES = snippets_modules_list(dict())


def add_parser(parser, module_name):
    return parser.add_parser(
        module_name, help=('Tasks snippets'),
        add_help=False)


def snippets_args(parser, argv, profile):
    lastparsers = parser.add_subparsers(dest='snippet')
    default_logdir = os.path.expanduser(os.path.join('~', '.bio_pype', 'logs'))
    parser.add_argument(
        '--log', dest='log', type=str, default=default_logdir,
        help=('Path used for the snippet logs. Default: %s' % default_logdir))
    for snippet_name in PYPE_SNIPPETS_MODULES:
        PYPE_SNIPPETS_MODULES[snippet_name].add_parser(lastparsers)
    args, extra = parser.parse_known_args(argv)
    try:
        used_snippet = args.snippet
        if used_snippet in PYPE_SNIPPETS_MODULES.keys():
            profile = get_profiles({})[profile]
            log = PypeLogger(used_snippet, args.log, profile)
            log.log.info('Prepare snippet %s' % used_snippet)
            log.log.info('Attempt to execute snippet %s' % used_snippet)
            PYPE_SNIPPETS_MODULES[used_snippet].snippet(
                lastparsers, extra, profile, log)
            log.log.info('Snippet %s executed' % used_snippet)

        else:
            if args.snippet is None:
                return parser.print_help()
            else:
                return parser.parse_args(args)
    except IndexError:
        return parser.print_help()


def snippets(parser, module_name, argv, profile):
    args = snippets_args(add_parser(parser, module_name),
                         argv, profile)
    return args
