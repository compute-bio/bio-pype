import os
import sys
from pype import __config__
from pype.misc import get_modules, Tee
from pype.modules.profiles import get_profiles
from pype.logger import PypeLogger

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='Snippets', add_help=False)


def snippets_args(parser, subparsers, argv, profile):
    lastparsers = parser.add_subparsers(dest='snippet')
    parser.add_argument('--log', dest='log', type=str, default=os.getcwd(),
                        help='Path used to write the snippet logs. Default  working directory.')
    snippets = get_modules(PYPE_SNIPPETS, lastparsers, {})
    args, extra = parser.parse_known_args(argv)
    try:
        used_snippet = args.snippet
        if used_snippet in snippets.keys():
            profile = get_profiles({})[profile]
            log = PypeLogger(used_snippet, args.log, profile)
            log.log.info('Prepare snippet %s' % used_snippet)
            #log.log.info('Redirect stdin/stderr to %s' % log.__path__)
            #restore_io = [sys.stdout, sys.stderr]
            #stdout = open(os.path.join(log.__path__, 'stdout'), 'wt')
            #stderr = open(os.path.join(log.__path__, 'stderr'), 'wt')
            #sys.stderr = Tee(sys.stderr, stderr)
            #sys.stdout = Tee(sys.stdout, stdout)
            log.log.info('Attempt to execute snippet %s' % used_snippet)
            snippets[used_snippet](parser, lastparsers,
                                   used_snippet, extra, profile, log)
            #sys.stdout, sys.stderr = restore_io
            #log.log.info('Restore system stdin/stderr')
            #stderr.close()
            #stdout.close()
            log.log.info('Snippet %s executed' % used_snippet)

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
