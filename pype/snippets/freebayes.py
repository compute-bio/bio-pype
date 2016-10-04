import os
import shlex
import subprocess
from pype.misc import generate_uid
from pype.env_modules import get_module_cmd


def requirements():
    return({'ncpu': 1, 'time': '48:00:00'})


def results(argv):
    try:
        output = argv['--out']
    except KeyError:
        output = argv['-o']
    return({'out': output})


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='A haplotype-based variant detector', add_help=False)


def freebayes_args(parser, subparsers, argv):
    parser.add_argument('-i', '--input', dest='input',
                        help='input bam file', required=True)
    parser.add_argument('-o', '--out', dest='out',
                        help='Output vcf file', required=True)
    return parser.parse_args(argv)


def freebayes(parser, subparsers, module_name, argv, profile, log):

    log.log.info('Process snippets arguments')
    args = freebayes_args(add_parser(
        subparsers, module_name), subparsers, argv)

    log.log.info('Load env module modules')
    module = get_module_cmd()
    module('add', 'tools')
    module('add', "/".join(map(str, profile.programs['freebayes'])))

    build = profile.genome_build
    log.log.info('Use genome build %s' % build)

    genome = profile.files['genome_fa']
    log.log.info('Use genome reference %s' % genome)

    log.log.info('Preparing freebayes command line')
    frebayes_cmd = ['freebayes', '--min-repeat-entropy', 1, '--no-partial-observations', '--report-genotype-likelihood-max',
                    '--min-alternate-fraction', '0.1', '--fasta-reference', genome,  args.input]

    frebayes_cmd = shlex.split(' '.join(map(str, frebayes_cmd)))

    log.log.info(' '.join(map(str, frebayes_cmd)))
    log.log.info('Open file %s in writing mode' % args.out)
    with open(args.out, 'wt') as output_file:
        log.log.info('Execute freebayes with python subprocess.Popen')
        freebayes_proc = subprocess.Popen(frebayes_cmd, stdout=output_file)
        out0 = freebayes_proc.communicate()[0]

    log.log.info('Terminate freebayes')
