
import re
import shlex
import subprocess
from pype.env_modules import get_module_cmd
from pype.mics import xopen


def requirements():
    return({'ncpu': 1, 'time': '800:00:00', 'mem': '1gb'})


def results(argv):
    try:
        output = argv['--out']
    except KeyError:
        output = argv['-o']
    output = re.sub('.gz$', '', output)
    output = re.sub('.seqz$', '', output)
    output = re.sub('.sqz$', '', output)
    return({'seqz': '%s.seqz.gz' % output,
            'idx': '%s.seqz.gz.tbi' % output})


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name,
                                 help=('Copy Number Estimation '
                                       'from Tumor Genome Sequencing Data'),
                                 add_help=False)


def merge_seqz_args(parser, subparsers, argv):
    parser.add_argument('-i', '--input', dest='input', nargs='*',
                        help='Normal sorted and indexed BAM file',
                        required=True)
    parser.add_argument('-o', '--out', dest='out',
                        help='Output seqz file', required=True)
    parser.add_argument('-w', '--window', dest='win', default=50, type=int,
                        help='Select a specific chromosome or coordinate')
    return parser.parse_args(argv)


def merge_seqz(parser, subparsers, module_name, argv, profile, log):

    log.log.info('Process snippets arguments')
    args = merge_seqz_args(add_parser(
        subparsers, module_name), subparsers, argv)

    log.log.info('Load env module modules')
    module = get_module_cmd()
    module('add', 'tools')
    module('add', "/".join(map(str, profile.programs['tabix'])))
    module('add', "/".join(map(str, profile.programs['samtools_1'])))
    module('add', "/".join(map(str, profile.programs['sequenza-utils'])))

    output = re.sub('.gz$', '', args.out)
    output = re.sub('.seqz$', '', output)
    output = re.sub('.sqz$', '', output)

    output_dir, output_file = os.path.split(os.path.abspath(output))

    log.log.info('Preparing merge_seqz command line')
    seqz_cmd = ['sequenza-utils', 'seqz_binning', '--seqx', '-',
                '--window', args.win, '-o', '%s.seqz.gz' % output]

    seqz_cmd = shlex.split(' '.join(map(str, seqz_cmd)))

    log.log.info(' '.join(map(str, seqz_cmd)))
    log.log.info('Execute sequenza-utils with python subprocess.Popen')
    sequenza_proc = subprocess.Popen(seqz_cmd, stdin=subprocess.PIPE)
    for seqz_file in args.input:
        with xopen(seqz_file, 'rt') as seqz:
            header = next(seqz)
            for line in seqz:
                sequenza_proc.stdin.write(line)
    sequenza_proc.stdin.close()
    out0 = sequenza_proc.communicate()[0]

    log.log.info('Terminate merge_seqz')
