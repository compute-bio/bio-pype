import os
import subprocess
import shlex
import shutil
import tempfile
from copy import copy
from glob import glob
from hashlib import sha256


def get_module_cmd():
    try:
        modules_home = os.environ.get('MODULESHOME')
        if modules_home:
            modules_path = os.path.join(modules_home, 'init/python.py')
            if os.path.exists(modules_path):
                modules = {}
                execfile(modules_path, modules)
                try:
                    return modules['module']
                except KeyError as e:
                    raise EnvModulesError(e)
            else:
                raise EnvModulesError("No python script %s" % modules_path)
        else:
            raise EnvModulesError(
                "No MODULESHOME variable found in the environment")
    except EnvModulesError as e:
        raise


def module_avail(module=None, modulepath=None):
    modulepath_cmd = 'module use %s' % modulepath
    command = 'module avail'
    if module:
        command = '%s %s' % (command, module)
    if modulepath is not None:
        modulepath_cmd = 'module use %s' % modulepath
        command = '%s && %s' % (modulepath_cmd, command)
    call_proc = subprocess.Popen(command, shell=True,
                                 stderr=subprocess.PIPE)
    while True:
        try:
            yield next(call_proc.stderr).decode('utf-8')
        except StopIteration:
            break


def program_string(program_dict):
    try:
        return '%s/%s' % (
            program_dict['path'], program_dict['version'])
    except KeyError:
        return '%s/%s' % (
            program_dict['namespace'], program_dict['version'])


class EnvModulesError(Exception):

    def __init__(self, message):
        self.message = message

    def __str__(self):
        return repr(self.message)


class Command:

    def __init__(self, cmd, name, runtime=None, log=None):
        self.cmd = shlex.split(cmd)
        self.name = name
        self.runtype = runtime
        self.stdin = subprocess.PIPE
        self.stdout = subprocess.PIPE
        self.procin = None

    def run(self):
        log.log.info('Prepare %s command line' % self.name)
        log.log.info(' '.join(map(str, self.cmd)))
        log.log.info(
            'Execute %s with python subprocess.Popen' % self.name)
        self.proc = subprocess.Popen(
            self.cmd, stdin=self.stdin, stdout=self.stdout)
        self.stdout = self.proc.stdout

    def pipe_in(self, command):
        log.log.info('Pipe in %s  in %s command' % (
            command.name, self.name))
        self.procin = command
        self.procin.run()
        self.stdin = self.procin.stdout

    def close(self):
        try:
            self.procin.stdout.close()
            log.log.info(
                'Close  %s stdout stream' % self.procin.name)
        except AttributeError:
            pass
        log.log.info('Terminate %s' % self.name)
        return self.proc.communicate()


class Namespace:

    def __init__(self, program_dict, log):
        self.type = None
        self.list = list()
        namespace_list = program_dict['namespace'].split('@')
        if len(namespace_list) == 2:
            self.type = namespace_list[0]
        elif len(namespace_list) == 1:
            self.type == 'path'
        else:
            log.log.error('Wrong Namespace format')
            raise Exception('Wrong Namespace format')
        supported_namespaces = (
            'path',
            'env_module',
            'docker'
        )
        if self.type not in supported_namespaces:
            log.log.error('Not supported namespace')
            raise Exception('Not supported namespace')
        if self.type == 'env_module':
            deps_list = program_dict['dependencies']
            for dep in deps_list:
                dep_dict = profile.program[dep]
                dep_nm = Namespace(dep_dict)
                if dep_nm.type != 'env_module':
                    log.log.error(
                        'All dependencies must be type env_module')
                    raise Exception(
                        'All dependencies must be type env_module')
                self.list += dep_nm.list
            self.list.append(
                program_string(program_dict))
        elif self.type == 'docker':
            nm = '%s:%s' % (
                program_dict['namespace'],
                program_dict['version']
            )
            self.list.append(nm)
        elif self.type == 'path':
            self.list.append(program_dict['namespace'])

    def first(self):
        return self.list[0]
