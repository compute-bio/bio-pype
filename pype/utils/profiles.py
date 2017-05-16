import os
import yaml
from pype.misc import package_files
from pype.env_modules import module_avail, program_string
from pype import __config__

PYPE_PROFILES = __config__.PYPE_PROFILES


def check_profile_files(profile):
    check_dict = dict()
    for key in profile.files:
        resource = profile.files[key]
        if os.path.isfile(resource):
            check_dict[key] = True
        elif os.path.isdir(resource):
            check_dict[key] = True
        else:
            check_dict[key] = False
    return check_dict


def check_programs_env_module(profile):
    check_dict = dict()
    for key in profile.programs:
        resource = profile.programs[key]
        mod_string = program_string(resource)
        try:
            modulepath = resource['modulepath']
        except KeyError:
            modulepath = None
        res_avail = module_avail(resource['path'], modulepath)
        check_dict[key] = False
        for line in res_avail:
            if mod_string in line:
                check_dict[key] = True
    return check_dict


def get_profiles(profs):
    profiles = package_files(PYPE_PROFILES, '.yaml')
    for profile in sorted(profiles):
        try:
            prof_name = os.path.basename(os.path.splitext(profile)[0])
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
            print("\t\tname: %s" % self.programs[program]['path'])
            print("\t\tversion: %s" % self.programs[program]['version'])
        print("File Path  : %s" % self.__path__)
