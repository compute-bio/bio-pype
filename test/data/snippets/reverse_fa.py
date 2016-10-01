import os
from pype.modules.profiles import get_profiles


def requirements():
    return({'ncpu': 1, 'time': '00:01:00'})


def results(argv):
    try:
        file = argv['--output']
    except KeyError:
        file = argv['-o']
    return({'out': file})


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='reverse a fasta sequence', add_help=False)


def reverse_fa_args(parser, subparsers, argv):
    parser.add_argument('-i', '--input', dest='input',
                        help='Input fasta file', required=True)
    parser.add_argument('-o', '--output', dest='output',
                        help='Input fasta file', required=True)
    return parser.parse_args(argv)


def reverse_fa(parser, subparsers, module_name, argv, profile, log):
    args = reverse_fa_args(add_parser(
        subparsers, module_name), subparsers, argv)
    with open(args.input, 'rt') as input, open(args.output, 'wt') as output:
        fasta_file = fasta(input)
        for item in fasta_file:
            output.write('>%s reverse\n' % item[0])
            l = len(item[1])
            while l > 61:
                output.write('%s\n' % item[1][l:l - 61:-1])
                l -= 61
            if l > 0:
                output.write('%s\n' % item[1][l::-1])


def fasta(file):
    header, sequence = '', ''
    for line in file:
        if line.startswith('>'):
            if sequence:
                yield (header, sequence)
            header = line[1:-1]
            sequence = ''
        else:
            sequence += line.strip()
    yield (header, sequence)
