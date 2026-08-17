import logging
import os
from shutil import copyfile


class ExtLog:

    def __init__(self, name, path, level):
        self.__name__ = name
        self.__path__ = os.path.join(path, self.__name__)
        if not os.path.exists(self.__path__):
            os.makedirs(self.__path__)
        self.log = logging.getLogger(name)
        self.log_file = os.path.join(self.__path__, "%s.log" % self.__name__)
        formatter = logging.Formatter(
            "%(levelname)s : %(asctime)s : %(message)s"
        )
        fileHandler = logging.FileHandler(self.log_file, mode="w")
        fileHandler.setFormatter(formatter)
        streamHandler = logging.StreamHandler()
        streamHandler.setFormatter(formatter)
        self.log.setLevel(level)
        self.log.addHandler(fileHandler)
        self.log.addHandler(streamHandler)


# Loggers belonging to code that has no PypeLogger to write to: the carbon
# cache, the carbon_intensity package, and the parts of a queue module that
# run where no ExtLog is in hand (an API client, a worker-side helper).
# Without this their warnings reach logging's last-resort stderr handler at
# WARNING and their info messages are dropped entirely, which is how a month
# of runs reported the flat carbon default with nothing in any log to say so.
# "pype.queues" is the parent of every queue module's logger
# ("pype.queues.<queue>"), so a queue diagnostic reaches the run's log file by
# propagation and no queue name appears here.
_LIBRARY_LOGGERS = (
    "pype.carbon",
    "carbon_intensity",
    "pype.runtime",
    "pype.queues",
)


def attach_library_loggers(ext_log, level=logging.INFO):
    """Route library diagnostics into *ext_log*'s file and stream handlers.

    Handlers attached by an earlier PypeLogger in the same process are dropped
    first: they point at a log file that belongs to a run that has finished.
    """
    for name in _LIBRARY_LOGGERS:
        library_log = logging.getLogger(name)
        for handler in list(library_log.handlers):
            if getattr(handler, "_pype_attached", False):
                library_log.removeHandler(handler)
        for handler in ext_log.log.handlers:
            handler._pype_attached = True
            library_log.addHandler(handler)
        library_log.setLevel(level)


class PypeLogger(ExtLog):

    def __init__(self, name, path, profile, level=logging.INFO):
        ExtLog.__init__(self, name, path, level=level)
        attach_library_loggers(self, level=level)
        self.log.info("Writing logs to folder %s", self.__path__)
        self.programs_logs = {}
        pype_env = [x for x in os.environ.keys() if x.startswith("PYPE")]
        for env_var in pype_env:
            self.log.info("%s=%s", env_var, os.environ[env_var])
        try:
            copyfile(
                profile.__path__, os.path.join(self.__path__, "profile.yaml")
            )
            self.log.info("Using profile %s", profile.__name__)
        except IOError as e:
            self.log.error("Profile IOError %s", e)
            raise e

    def add_log(self, name, level=logging.INFO):
        self.programs_logs[name] = ExtLog(name, self.__path__, level=level)
