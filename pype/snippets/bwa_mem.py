import os
import shlex
import subprocess
import datetime
import random
import string
from pype.modules.profiles import get_profiles
from pype.env_modules import get_module_cmd

def requirements():
    return({'ncpu': 8, 'time': '24:00:00'})

def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='Align fastQ file with the BWA mem algorithm', add_help=False)


def bwa_mem_args(parser, subparsers, argv):
    parser.add_argument('-h', dest='header',
                        help='Header file containing the @RG groups',
                        required=True)
    parser.add_argument('-1', dest='f1',
                        help='First mate fastQ file',
                        required=True)
    parser.add_argument('-2', dest='f2',
                        help='Second mate fastQ file',
                        required=True)
    parser.add_argument('-t', '--tmp', dest='tmp',
                        help='Temporary folder',
                        default='/scratch')
    parser.add_argument('-o', '--out', dest='out',
                        help='Output name for the bam file',
                        default=None)
    return parser.parse_args(argv)


def bwa_mem(parser, subparsers, module_name, argv, profile):

    profile = get_profiles({})[profile]

    module = get_module_cmd()
    module('add', 'tools', 'ngs')
    module('add', "/".join(map(str, profile.programs['bwa'])))
    module('add', "/".join(map(str, profile.programs['biobambam'])))
    module('add', "/".join(map(str, profile.programs['samtools_1'])))

    genome = profile.files['genome_fa_gz']
    header = None
    args = bwa_mem_args(add_parser(subparsers, module_name), subparsers, argv)

    if args.header.startswith('@RG'):
        header = args.header
    else:
        try:
            with open(args.header, 'rb') as head_file:
                for line in head_file:
                    if line.startswith('@RG'):
                        header = line.strip()
                        break
        except IOError:
            print("No file")
    if not header:
        print("error")
    header = "\'%s\'" % header
    bwa_cmd = ['bwa', 'mem', '-t', '8', '-T', '0',
               '-R', header, genome, args.f1, args.f2]

    random_str = ''.join(random.choice(
        string.ascii_uppercase + string.digits) for _ in range(12))
    # bamsort_cmd = ['bamsort', 'inputformat=sam', 'level=1', 'inputthreads=1', 'outputthreads=1',
    #               'calmdnm=1', 'calmdnmrecompindetonly=1', 'calmdnmreference=%s' % genome,
    #               'tmpfile=%s' % os.path.join(args.tmp, 'bamsort_%s' % datetime.datetime.now().strftime("%y%m%d%H%M%S"))]
    bamsort_cmd = ['samtools', 'sort', '-l', '1', '-@', '2', '-O', 'bam',
                   '-T', '%s' % os.path.join(args.tmp, 'bamsort_%s_%s' % (random_str, datetime.datetime.now().strftime("%y%m%d%H%M%S.%f")))]

    if args.out:
        #bamsort_cmd.append('O=%s' % args.out)
        bamsort_cmd = bamsort_cmd + ['-o', '%s' % args.out]

    bwa_cmd = shlex.split(' '.join(map(str, bwa_cmd)))
    bamsort_cmd = shlex.split(' '.join(map(str, bamsort_cmd)))

    bwa_proc = subprocess.Popen(bwa_cmd, stdout=subprocess.PIPE)

    bamsort_proc = subprocess.Popen(bamsort_cmd, stdin=bwa_proc.stdout,
                                    stdout=subprocess.PIPE)
    bwa_proc.stdout.close()
    out0 = bamsort_proc.communicate()[0]
    if args.out:
        samtools_cmd = ['samtools', 'index', args.out]
        samtools_proc = subprocess.Popen(samtools_cmd)
        out1 = samtools_proc.communicate()[0]
