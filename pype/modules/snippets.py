import os
from pype import __config__
from pype.misc import get_modules
from pype.modules.profiles import get_profiles
from pype.logger import PypeLogger

from pype.__config__ import PYPE_SNIPPETS as PYPE_SNIPPETS


def add_parser(parser, module_name):
    return parser.add_parser(module_name,
                                 help=('Single tasks implementations'),
                                 add_help=False)


def snippets_args(parser, argv, profile):
    lastparsers = parser.add_subparsers(dest='snippet')
    default_logdir = os.path.expanduser(os.path.join('~', '.bio_pype', 'logs'))
    parser.add_argument('--log', dest='log', type=str, default=default_logdir,
                        help=('Path used for the snippet logs. '
                              'Default: %s' % default_logdir))
    snippets_dict = get_modules(PYPE_SNIPPETS, lastparsers, {})
    args, extra = parser.parse_known_args(argv)
    try:
        used_snippet = args.snippet
        if used_snippet in snippets_dict.keys():
            profile = get_profiles({})[profile]
            log = PypeLogger(used_snippet, args.log, profile)
            log.log.info('Prepare snippet %s' % used_snippet)
            log.log.info('Attempt to execute snippet %s' % used_snippet)
            snippets_dict[used_snippet](lastparsers,
                                   used_snippet, extra, profile, log)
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
