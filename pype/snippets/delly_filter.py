import os
import re
import shlex
import subprocess
from pype.misc import generate_uid
from pype.env_modules import get_module_cmd


def requirements():
    return({'ncpu': 1, 'time': '12:00:00'})


def results(argv):
    try:
        output = argv['--out']
    except KeyError:
        output = argv['-o']
    output = '%s.gz' % output
    return({'vcf': output, 'tbi': '%s.tbi' % output})


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='Combine and filter delly structural variants results', add_help=False)


def delly_filter_args(parser, subparsers, argv):
    parser.add_argument('-i', '--input', dest='vcfs', nargs='*',
                        help='List of VCF/BCF files to merge and filter', required=True)
    parser.add_argument('-o', '--out', dest='out',
                        help='Output VCF file', required=True)
    return parser.parse_args(argv)


def delly_filter(parser, subparsers, module_name, argv, profile, log):

    log.log.info('Process snippets arguments')
    args = delly_filter_args(add_parser(
        subparsers, module_name), subparsers, argv)

    log.log.info('Load env module modules')
    module = get_module_cmd()
    module('add', 'tools')
    module('add', "/".join(map(str, profile.programs['tabix'])))
    module('add', "/".join(map(str, profile.programs['bcftools'])))
    module('add', "/".join(map(str, profile.programs['vcftools'])))
    module('add', "/".join(map(str, profile.programs['delly-filter'])))

    output = re.sub('.bcf$', '', args.out)
    output = re.sub('.gz$', '', output)
    output = re.sub('.vcf$', '', output)

    output_merged = '%s_merged.vcf.gz' % output

    output_dir, output_file = os.path.split(os.path.abspath(output))
    if not os.path.exists(output_dir):
        log.log.info('Create output directory %s' % output_dir)
        os.makedirs(output_dir)

    log.log.info('Preparing bcftools concat command line')
    merge_cmd = ['bcftools', 'concat', '-O', 'v'] + args.vcfs
    bgzip_cmd = ['bgzip', '-c']
    tabix_cmd = ['tabix', '-p', 'vcf', '-f', '%s.vcf.gz' % output]

    merge_cmd = shlex.split(' '.join(map(str, merge_cmd)))
    bgzip_cmd = shlex.split(' '.join(map(str, bgzip_cmd)))
    tabix_cmd = shlex.split(' '.join(map(str, tabix_cmd)))
    log.log.info('Open file %s to write merged vcf output' % output_merged)
    with open(output_merged, 'rt') as merged_vcf:

        log.log.info(' '.join(map(str, merge_cmd)))
        log.log.info('Execute vcf-merge with python subprocess.Popen')
        merge_proc = subprocess.Popen(merge_cmd, stdout=subprocess.PIPE)
        bgzip_proc = subprocess.Popen(bgzip_cmd, stdout=merged_vcf)
        merge_proc.stdout.close()
        out0 = bgzip_proc.communicate()[0]

    #out0 = delly_filter_proc.communicate()[0]

    log.log.info('Index the vcf output')

    log.log.info(' '.join(map(str, tabix_cmd)))
    tabix_proc = subprocess.Popen(tabix_cmd)
    out2 = tabix_proc.communicate()[0]
    log.log.info('Terminate delly_filter')
