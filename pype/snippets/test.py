import argparse

def add_parser(subparsers, module_name):
   return subparsers.add_parser(module_name, help = 'test_snippets', add_help = False)


def test_args(parser, subparsers, argv):
   parser.add_argument('--test', dest = 'test',
                   help='Test metavar', required = True)
   parser.add_argument('-o', dest = 'opt', type = str,
                   help='test option')
   print(argv)
   return parser.parse_args(argv)

def test(parser, subparsers, module_name, argv):
   args = test_args(add_parser(subparsers, module_name), subparsers, argv)
   #print(args)
   print("Hello Test")
   #print(args)
