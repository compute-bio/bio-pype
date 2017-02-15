from pype import __config__
from pype.misc import package_files
import os
import yaml

PYPE_PROFILES = __config__.PYPE_PROFILES


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name,
                                 help=('Defined set of databases '
                                       'softwares and meta information'),
                                 add_help=False)


def profiles_args(parser, subparsers, argv):
    lastparsers = parser.add_subparsers(dest='profile')
    profiles = get_profiles({}, lastparsers)
    args, extra = parser.parse_known_args(argv)
    try:
        used_profile = args.profile
        if used_profile in profiles.keys():
            profiles[used_profile].describe()
        else:
            try:
                if args.snippet is None:
                    return parser.print_help()
                else:
                    return parser.parse_args(args)
            except AttributeError:
                return parser.print_help()
    except IndexError:
        return parser.print_help()


def profiles(parser, subparsers, module_name, argv, profile):
    args = profiles_args(add_parser(subparsers, module_name),
                         subparsers, argv)
    return args


def get_profiles(profs, subparsers=None):
    profiles = package_files(PYPE_PROFILES, '.yaml')
    for profile in sorted(profiles):
        try:
            with open(profile, 'rb') as prof:
                prof_dict = yaml.load(prof)
                prof_name = os.path.basename(os.path.splitext(profile)[0])
                if subparsers:
                    subparsers.add_parser(prof_name, help=prof_dict['info'][
                                          'description'], add_help=False)
                profs[prof_name] = Profile(profile, prof_name)
        except AttributeError:
            pass
    return profs


class Profile:

    def __init__(self, path, name):
        self.__path__ = path
        self.__name__ = name
        with open(self.__path__, 'rb') as file:
            profile = yaml.safe_load(file)
            for key in profile:
                setattr(self, key, profile[key])

    def describe(self):
        print("Name       : %s" % self.__name__)
        print("Description: %s" % self.info["description"])
        print("Date       : %s" % self.info["date"])
        print("Files      :")
        for file in self.files:
            print("\tID: %s" % file)
            print("\t\tpath: %s" % self.files[file])
        print("Programs   :")
        for program in self.programs:
            print("\tID: %s" % program)
            print("\t\tname: %s" % self.programs[program][0])
            print("\t\tversion: %s" % self.programs[program][1])
        print("File Path  : %s" % self.__path__)
