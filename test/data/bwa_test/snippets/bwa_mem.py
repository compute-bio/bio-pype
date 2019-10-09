import os
import shlex
import subprocess
from pype.misc import generate_uid
from pype.process import Command


def requirements():
    return({'ncpu': 8, 'time': '24:00:00'})


def results(argv):
    try:
        file = argv['--out']
    except KeyError:
        file = argv['-o']
    return({'bam': file, 'bai': '%s.bai' % file})


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name,
                                 help=('Align fastQ file with the '
                                       'BWA mem algorithm'),
                                 add_help=False)


def bwa_mem_args(parser, subparsers, argv):
    parser.add_argument('-h', dest='header',
                        help=('Header file containing the @RG groups, or '
                              'the comma separated header line'),
                        required=True)
    parser.add_argument('-1', dest='f1',
                        help='First mate fastQ file',
                        required=True)
    parser.add_argument('-2', dest='f2',
                        help=('Second mate fastQ file. '
                              'Not required if single end'),
                        required=False)
    parser.add_argument('-t', '--tmp', dest='tmp',
                        help='Temporary folder',
                        default='/scratch')
    parser.add_argument('-o', '--out', dest='out',
                        help='Output name for the bam file',
                        default=None)
    return parser.parse_args(argv)


def bwa_mem(parser, subparsers, module_name, argv, profile, log):

    log.log.info('Process snippets arguments')
    args = bwa_mem_args(add_parser(subparsers, module_name), subparsers, argv)

    bwa_prof = profile.programs['bwa']
    samtools_prof = profile.programs['samtools_1']

    genome = profile.files['genome_fa_gz']
    log.log.info('Use genome file %s' % genome)

    header = None

    log.log.info('Read the reads group tag (@RG):')
    if args.header.startswith('@RG'):
        header = '\t'.join(args.header.rstrip().split(','))
    else:
        try:
            with open(args.header, 'rb') as head_file:
                for line in head_file:
                    if line.startswith('@RG'):
                        header = line.rstrip()
                        break
        except IOError as e:
            log.log.error('@RG argument %s not a file ' % args.header)
            raise e
    if not header:
        log.log.error('No read group available')
    if args.f2 is None:
        log.log.info('Prepare single end alignemnt')
        fastq_files = [args.f1]
    else:
        log.log.info('Prepare paired end alignemnt')
        fastq_files = [args.f1, args.f2]
    log.log.info('Prepare bwa mem command line')
    header = "\'%s\'" % header.replace('\t', '\\t')
    # bwa_cmd = 'bwa mem -t 8 -T 0 -R  %s %s %s' % (
    #     header, genome, ' '.join(fastq_files))
    bwa_cmd = 'bwa mem -t 8 -T 0 %s %s' % (
        genome, ' '.join(fastq_files))
    random_str = generate_uid()
    bamsort_cmd = 'samtools sort -l 1 -@ 2 -O bam -T %s ' % (
        os.path.join(args.tmp, 'bamsort_%s' % random_str))
    index_cmd = 'samtools index %s' % args.out

    if args.out:
        bamsort_cmd = '%s -o %s' % (bamsort_cmd, args.out)
    bwa = Command(bwa_cmd, log, profile, name='bwa')
    sort = Command(bamsort_cmd, log, profile, name='sort')
    index = Command(index_cmd, log, profile, name='index')

    bwa.add_namespace(bwa_prof)
    sort.add_namespace(samtools_prof)
    index.add_namespace(samtools_prof)

    for fastq in fastq_files:
        bwa.add_input(fastq)
    bwa.add_input(genome, 'recursive')
    sort.add_output(
        os.path.join(args.tmp, 'bamsort_%s' % random_str))
    if args.out:
        sort.add_output(args.out)
        index.add_input(args.out)
        index.add_output('%s.bai' % args.out)

    sort.pipe_in(bwa)
    sort.run()
    sort.close()
    if args.out:
        log.log.info('Creating BAM indexes.')
        index.run()
        index.close()

