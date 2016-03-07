#!/usr/bin/env python
# -*- coding: utf-8 -*-


VERSION = "0.0.1"
DATE    = "7 March 2016"
AUTHOR  = "Favero Francesco"
MAIL    = "francesco.favero@bric.ku.dk"

import sys, argparse
from sequenza.misc import package_contents, DefaultHelpParser, SubcommandHelpFormatter
import sequenza.programs

def main():
   '''
   Execute the function with args
   '''
   parser = DefaultHelpParser(prog = 'sequenza-utils', formatter_class=lambda prog: SubcommandHelpFormatter(prog, max_help_position=20, width=75),
                              description='Sequenza Utils is an ensemble of tools capable of perform various tasks, primarily aimed to convert bam/pileup files to a format usable by the sequenza R package',
                              epilog = 'This is version {0} - Francesco Favero - {1}'.format(VERSION, DATE))
   subparsers = parser.add_subparsers(dest='module')

   modules = package_contents(sequenza.programs)
   progs = {}
   for module in modules:
      try:
         __import__(module)
         module_name = module.split('.')[-1]
         m = getattr(sequenza.programs, module_name)
         m.add_parser(subparsers, module_name)
         progs[module_name] = getattr(m, module_name)
      except AttributeError:
         pass
   try:
      used_module =  sys.argv[1]
      if used_module in progs.keys():
         progs[used_module](parser, subparsers, used_module)
      else:
         return parser.parse_args()
   except IndexError:
      return parser.parse_args(['-h'])

if __name__ == "__main__":
   main()
