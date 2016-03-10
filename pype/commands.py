#!/usr/bin/env python
# -*- coding: utf-8 -*-


import sys, argparse
from pype.misc import get_modules, DefaultHelpParser, SubcommandHelpFormatter
import pype.modules, pype.profiles
from pype.modules.profiles import get_profiles
from pype import __version__

VERSION = __version__.VERSION
DATE    = __version__.DATE
AUTHOR  = __version__.AUTHOR
MAIL    = __version__.MAIL

def main():
   '''
   Execute the function with args
   '''
   parser = DefaultHelpParser(prog = 'pype', formatter_class=lambda prog: SubcommandHelpFormatter(prog, max_help_position=20, width=75),
                              description='Slim and simple framework to ease the managements of data, tools and pipelines in the computerome HPC', add_help = False,
                              epilog = 'This is version {0} - Francesco Favero - {1}'.format(VERSION, DATE))
   parser.add_argument('-p', '--profile', dest = 'profile', type = str, default = 'default',
                       help = 'Slect profile to set reference genome and tools versions')
   subparsers = parser.add_subparsers(dest='module')


   modules  = get_modules(pype.modules, subparsers, {})
   args, extra = parser.parse_known_args()
   try:
      used_module   = args.module
      used_profile  = args.profile
      profile       = get_profiles(pype.profiles, subparsers, {})[used_profile]
      if used_module in modules.keys():
         modules[used_module](parser, subparsers, used_module, extra, profile)
      else:
         if args.module == None:
            return parser.print_help()
         else:
            return parser.parse_args(args)
   except IndexError:
      return parser.print_help()

if __name__ == "__main__":
   main()
