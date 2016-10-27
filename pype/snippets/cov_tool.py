import re
import shlex
import subprocess

from pype.env_modules import get_module_cmd


def requirements():
    return({'ncpu': 1, 'time': '72:00:00'})


def results(argv):
    try:
        output = argv['--out']
    except KeyError:
        output = argv['-o']
    output = re.sub('.gz$', '', output)
    output = re.sub('.cov$', '', output)
    return({'cov': '%s.cov.gz' % output, 'log': '%s.cov.log' % output})


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name,
                                 help=('Compute coverage with '
                                       'the cov tool from Delly'),
                                 add_help=False)


def cov_tool_args(parser, subparsers, argv):
    parser.add_argument('-b', '--bam', dest='bams', nargs='*',
                        help='One or more BAM file', required=True)
    parser.add_argument('-o', '--out', dest='out',
                        help='Output name for the cov file',
                        required=True)
    parser.add_argument('-w', '--window', dest='window',
                        help='Wiondow size in nt', type=int,
                        default=10000)
    return parser.parse_args(argv)


def cov_tool(parser, subparsers, module_name, argv, profile, log):

    log.log.info('Process snippets arguments')
    args = cov_tool_args(add_parser(subparsers, module_name),
                         subparsers, argv)
    log.log.info('Load env module modules')
    module = get_module_cmd()
    module('add', 'tools', 'ngs')
    module('add', "/".join(map(str, profile.programs['cov_tool'])))

    output = re.sub('.gz$', '', args.out)
    output = re.sub('.cov$', '', output)
    output = '%s.cov.gz' % output

    log.log.info('Preparing cov command line')
    cov_cmd = ['cov', '-s', args.window, '-o', args.window,
               '-f', output]
    cov_cmd += args.bams

    log_out = '%s.log' % re.sub('.gz$', '', output)

    log.log.info(' '.join(map(str, cov_cmd)))
    cov_cmd = shlex.split(' '.join(map(str, cov_cmd)))
    log.log.info('Open file %s to store log information' % log_out)
    with open(log_out, 'wt') as log_cov:
        log.log.info('Execute cov with python subprocess.Popen')
        cov_proc = subprocess.Popen(cov_cmd, stdout=log_cov)
        out = cov_proc.communicate()[0]
    log.log.info('Terminate cov_tool')
