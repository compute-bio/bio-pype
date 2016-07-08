import os
import sys
import logging
import yaml
from shutil import copyfile
from pype.misc import generate_uid


def do_logger(name, file_name, level):
    log = logging.getLogger(name)
    formatter = logging.Formatter('%(asctime)s : %(message)s')
    fileHandler = logging.FileHandler(file_name, mode='w')
    fileHandler.setFormatter(formatter)
    streamHandler = logging.StreamHandler()
    streamHandler.setFormatter(formatter)
    log.setLevel(level)
    log.addHandler(fileHandler)
    log.addHandler(streamHandler)
    return logging.getLogger(name)


class PypeLogger:

    def __init__(self, base_name, path, profile):
        self.__name__ = base_name
        self.__path__ = os.path.join(path, self.__name__)
        if not os.path.exists(self.__path__):
            os.makedirs(self.__path__)
        self.programs_logs = {}
        self.log = do_logger(self.__name__, os.path.join(
            self.__path__, 'pype_%s.log' % self.__name__), level=logging.INFO)
        pype_env = [x for x in os.environ.keys() if x.startswith('PYPE')]
        for env_var in pype_env:
            self.log.info('%s=%s' % (env_var, os.environ[env_var]))
        try:
            copyfile(profile.__path__, os.path.join(
                self.__path__, 'profile.yaml'))
            self.log.info('using profile %s' % profile.__name__)
        except IOError as e:
            self.log.error('Profile IOError %s' % e)
            raise e

    def add_log(self, name, level=logging.INFO):
        if not os.path.exists(os.path.join(self.__path__, name)):
            os.makedirs(os.path.join(self.__path__, name))
        file_log = os.path.join(self.__path__, name, '%s.log' % name)
        self.programs_logs[name] = do_logger(name, file_log, level=level)


