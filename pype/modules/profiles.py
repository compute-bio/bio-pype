from pype.misc import package_files
import pype.profiles
import os, argparse, pprint, yaml

def add_parser(subparsers, module_name):
   return subparsers.add_parser(module_name, help = 'List of profiles', add_help = False)

def profiles_args(parser, subparsers, argv):
   lastparsers = parser.add_subparsers(dest='profile')
   profiles = get_profiles(pype.profiles, lastparsers, {})
   args, extra = parser.parse_known_args(argv)
   try:
      used_profile =  args.profile
      if used_profile in profiles.keys():
         profiles[used_profile].describe()
      else:
         if args.snippet == None:
            return parser.print_help()
         else:
            return parser.parse_args(args)
   except IndexError:
      return parser.print_help()

def profiles(parser, subparsers, module_name, argv):
   args = profiles_args(add_parser(subparsers, module_name), subparsers, argv)

def get_profiles(parent, subparsers, profs):
   profiles = package_files(parent, '.yaml')
   for profile in profiles:
      try:
         with open(profile, 'rb') as prof:
            prof_dict = yaml.load(prof)
            prof_name = os.path.basename(profile).strip('.yaml')
            subparsers.add_parser(prof_name, help = prof_dict['info']['description'], add_help = False)
            profs[prof_name] = ProfileFile(profile)
      except AttributeError:
         pass
   return profs

class ProfileFile:
   def __init__(self, path):
      self.file = path
   def describe(self):
      with open(self.file, 'rb') as file:
         profile = yaml.safe_load(file)
      pp = pprint.PrettyPrinter(indent=3)
      pp.pprint(profile)
