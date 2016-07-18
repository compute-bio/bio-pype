import os
import shlex
import subprocess
from pype.misc import generate_uid
from pype.env_modules import get_module_cmd


def requirements():
    return({'ncpu': 1, 'time': '48:00:00'})


def results(argv):
    try:
        path = argv['--out']
    except KeyError:
        path = argv['-o']

    return([os.path.join(path, 'mutect_%s.vcf' % argv['--sample']),
            [os.path.join(path, 'mutect_%s_id.coverage' % argv['--sample'])]])


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='Call germline and somatic variants with mutect', add_help=False)


def mutect_args(parser, subparsers, argv):
    parser.add_argument('-n', '--normal', dest='normal',
                        help='Normal BAM file', required=True)
    parser.add_argument('-t', '--tumor', dest='tumor',
                        help='Tumor BAM file', required=True)
    parser.add_argument('--initial-lod', dest='ilod', type=float
                        help='Initial LOD threshold for calling tumor variant', default=4.0)
    parser.add_argument('--lod', dest='lod', type=float
                        help='LOD threshold for calling tumor variant', default=6.3)
    parser.add_argument('-o', '--out', dest='out',
                        help='Output directory', required=True)
    parser.add_argument('--sample', dest='sample',
                        help='Sample name used to write the file name', required=True)
    return parser.parse_args(argv)


def mutect(parser, subparsers, module_name, argv, profile, log):

    log.log.info('Process snippets arguments')
    args = mutect_args(add_parser(subparsers, module_name), subparsers, argv)

    log.log.info('Load env module modules')
    module = get_module_cmd()
    module('add', 'tools', 'ngs')
    module('add', "/".join(map(str, profile.programs['java7'])))
    module('add', "/".join(map(str, profile.programs['mutect'])))

    genome = profile.files['genome_fa']
    cosmic = profile.files['cosmic']
    dbSNP = profile.files['dbSNP']
    exons = profile.files['exons_lins']
    log.log.info('Use genome file %s' % genome)
    log.log.info('Use Cosmic DB at %s' % cosmic)
    log.log.info('Use dbSNP DB at %s' % dbSNP)
    log.log.info('Use exon list at %s' % exons)

    log.log.info('Preparing mutect command line')
    mutect_cmd = ['mutect',  '--analysis_type', 'MuTect', '--reference_sequence', genome,
                  '--intervals', exons, '--input_file:normal', args.normal, '--input_file:tumor', args.tumor,
                  '--out', args.out, '--cosmic', cosmic, '--dbsnp', dbSNP, '--tumor_lod'. args.lod,
                  '--initial_tumor_lod', args.ilod, '--coverage_file', os.path.join(args.out, 'mutect_%s_id.coverage' args.sample),
                  '--vcf', os.path.join(args.out, 'mutect_%s.vcf' args.sample)]
    log.log.info(' '.join(map(str, mutect_cmd)))

    mutect_cmd = shlex.split(' '.join(map(str, mutect_cmd)))
    log.log.info('Execute mutect python subprocess.Popen')
    mutect_proc = subprocess.Popen(mutect_cmd, stdout=subprocess.PIPE)

    out0 = mutect_proc.communicate()[0]
    log.log.info('Terminate mutect')
