from pype.env_modules import get_module_cmd
import argparse

def add_parser(subparsers, module_name):
   return subparsers.add_parser(module_name, help = 'Align fastQ file with the BWA mem algorithm', add_help = False)


def bwa_mem_args(parser, subparsers, argv):
   parser.add_argument('--test', dest = 'test',
                   help='Test metavar', required = True)
   parser.add_argument('-o', dest = 'opt', type = str,
                   help='test option')
   return parser.parse_args(argv)

def bwa_mem(parser, subparsers, module_name, argv, profile):
   module = get_module_cmd()
   module('list')
   module('add', 'tools')
   for program in profile.programs:
      module('add', "/".join(map(str, profile.programs[program])))
   module('list')
   args = bwa_mem_args(add_parser(subparsers, module_name), subparsers, argv)
   if args.opt:
      greetings = args.opt
   else:
      greetings = 'Hello'
   print(" ".join(map(str, [greetings, args.test])))



#module add tools ngs
#module add bwa/0.7.12
#module add biobambam2/2.0.27

#GENOME=/home/databases/sanger/PanCancer/hs37d5/genome.fa.gz

#HEADER_FILE=$1
#F1=$2
#F2=$3

#header=$( cat $HEADER_FILE | head -n 1)

#bwa mem -t 8 -T 0 -R "$header" $GENOME $F1 $F2 
