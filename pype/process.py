##
# cSpell:word pype, Popen, deps, procin, geteuid, getegid, mkdtemp, udocker

import os
import subprocess
import shlex
import random
import string
import tempfile
from copy import copy
from datetime import datetime
from glob import glob
from hashlib import sha256
from pype.__config__ import PYPE_TMP
from pype.exceptions import EnvModulesError


def get_module_cmd():
    try:
        modules_home = os.environ.get('MODULESHOME')
        if modules_home:
            modules_path = os.path.join(modules_home, 'init/python.py')
            if os.path.exists(modules_path):
                modules = {}
                with open(modules_path, 'rb') as env_modules:
                    exec(env_modules.read(), modules)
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


def is_in_directory(x, y):
    path_b = os.path.join(
        os.path.realpath(y), '')
    path_a = os.path.realpath(x)
    return os.path.commonprefix(
        [path_a, path_b]) == path_b


def has_same_basedir(x, y):
    path_a = os.path.dirname(
        os.path.realpath(x))
    path_b = os.path.dirname(
        os.path.realpath(y))
    return path_a == path_b


class Namespace:

    def __init__(self, program_dict, log, profile):
        self.type = None
        self.list = list()
        self.log = log
        namespace_list = program_dict['namespace'].split('@')
        if len(namespace_list) == 2:
            self.type = namespace_list[0]
            self.log.info('Set namespace to %s' % self.type)
            namespace_item = namespace_list[1]
        elif len(namespace_list) == 1:
            self.type = 'path'
            self.log.info('Set namespace to %s' % self.type)
            namespace_item = namespace_list[0]
        else:
            self.log.error('Wrong Namespace format')
            raise Exception('Wrong Namespace format')
        supported_namespaces = (
            'path',
            'env_module',
            'docker'
        )
        if self.type not in supported_namespaces:
            self.log.error(
                'Not supported namespace names %s' % self.type)
            raise Exception(
                'Not supported namespace %s' % self.type)
        if self.type == 'env_module':
            try:
                deps_list = program_dict['dependencies']
            except KeyError:
                deps_list = list()
            for dep in deps_list:
                dep_dict = profile.programs[dep]
                dep_nm = Namespace(dep_dict, self.log, profile)
                if dep_nm.type != 'env_module':
                    self.log.error(
                        'All dependencies must be type env_module')
                    raise Exception(
                        'All dependencies must be type env_module')
                self.list += dep_nm.list
            self.list.append(
                program_string(
                    {
                        'namespace': namespace_item,
                        'version': program_dict['version']
                    }
                ))
        elif self.type == 'docker':
            docker_cmd = 'docker'
            try:
                docker_cmd = os.environ['PYPE_DOCKER']
            except KeyError:
                pass
            docker_runtime = os.path.basename(docker_cmd)
            if docker_runtime == 'singularity':
                
                nm = '%s_%s.sif' % (
                    namespace_item,
                    program_dict['version']
                )
            else:                
                nm = '%s:%s' % (
                    namespace_item,
                    program_dict['version']
                )
            self.list.append(nm)
        elif self.type == 'path':
            self.list.append(namespace_item)

    def first(self):
        return self.list[0]


class Volume:

    def __init__(self, path, output=False, bind_prefix='/var/lib/pype'):
        self.mode = 'ro'
        self.volume_str = '--volume=%(host_file)s:%(docker_file)s:%(mode)s'
        self.path = path
        self.to_bind = path
        now = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        uid = '%s%s' % (now, path)
        random = sha256(uid.encode('utf-8')).hexdigest()
        self.bind_volume = os.path.join(
            bind_prefix, random, os.path.basename(self.to_bind))
        if output is True:
            self.mode = 'rw'
            self.to_bind = os.path.dirname(path)
            self.bind_volume = os.path.join(
                bind_prefix, random, os.path.basename(self.to_bind))
            self.bind_file = os.path.join(
                self.bind_volume, os.path.basename(self.path))
        else:
            self.bind_file = self.bind_volume

    def remove_mode(self):
        self.mode = ''
        self.volume_str = '--volume=%(host_file)s:%(docker_file)s'

    def singularity_volume(self):
        self.volume_str = '--bind %(host_file)s:%(docker_file)s:%(mode)s'

    def replace_bind_volume(self, bind_path):
        bind_file_i = os.path.join(
            bind_path,
            os.path.basename(self.bind_file))
        self.bind_file = bind_file_i
        self.bind_volume = bind_file_i

    def replace_bind_dirname(self, bind_path):
        bind_file_i = os.path.join(
            os.path.dirname(bind_path),
            os.path.basename(self.bind_file))
        self.bind_file = bind_file_i
        self.bind_volume = bind_file_i

    def to_str(self):
        return self.volume_str % {
            'host_file': self.to_bind,
            'docker_file': self.bind_volume,
            'mode': self.mode
        }


class Command:

    def __init__(self, cmd, log, profile, name=''):
        self.cmd = shlex.split(cmd)
        self.name = name
        self.profile = profile
        self.stdin = subprocess.PIPE
        self.stdout = subprocess.PIPE
        self.procin = None
        self.inputs = list()
        self.outputs = list()
        self.volumes = list()
        self.uid = os.geteuid
        self.gid = os.getegid
        self.log = log.log
        self.random_dir = '/' + ''.join(
            [random.choice(string.ascii_letters) for _ in range(6)])
        self.tmp = PYPE_TMP
        if self.name == '':
            self.log.warning('Proceeding with unnamed Command')

    def add_output(self, out_file):
        if out_file not in self.outputs:
            self.outputs.append(out_file)

    def add_input(self, in_file, match='exact'):
        '''
        The match argument can be either exact or recursive.
        - exact will match only the specified file
        - recursive will match all the file with the same prefix
          of the specified file
        '''
        if match == 'recursive':
            inputs = glob('%s*' % in_file)
            for in_file in inputs:
                self.add_input(in_file, 'exact')
        elif in_file not in self.inputs:
            self.inputs.append(in_file)

    def add_volume(self, path, output=False):
        n_volumes = len(self.volumes)
        volume = Volume(path, output=output)
        if output is True:
            path = os.path.dirname(path)
        for i in range(n_volumes):
            path_i = self.volumes[i].to_bind
            if (is_in_directory(path_i, path)):
                self.volumes[i].replace_bind_volume(
                    volume.bind_volume)
            elif (is_in_directory(path, path_i)):
                volume.replace_bind_volume(
                    self.volumes[i].bind_volume)
            elif has_same_basedir(path, path_i):
                volume.replace_bind_dirname(
                    self.volumes[i].bind_volume)

        self.volumes.append(volume)

    def add_namespace(self, namespace):
        self.namespace = Namespace(namespace, self.log, self.profile)

    def docker(self, local_script):
        try:
            docker = os.environ['PYPE_DOCKER']
        except KeyError:
            docker = 'docker'
        self.docker_runtime = os.path.basename(docker)
        docker_cwd = tempfile.mkdtemp(dir=self.tmp)
        docker_data = {
            'user': self.uid(),
            'group': self.gid(),
            'random_dir': self.random_dir,
            'docker': docker,
            'cwd': docker_cwd,
        }
        cmd = copy(self.cmd)
        if self.docker_runtime == 'udocker':
            docker_cmd = (
                '%(docker)s --quiet run -i --rm '
                '--user=%(user)i:%(group)i '
                '--workdir=/var/spool/pype '
                '--volume=%(cwd)s:/var/spool/pype') % docker_data
        elif self.docker_runtime == 'singularity':
            docker_cmd = (
                '%(docker)s --quiet exec '
                '--contain --pid --ipc '
                '--pwd %(random_dir)s '
                '--home %(cwd)s:%(random_dir)s') % docker_data
        else:
            docker_cmd = (
                '%(docker)s run -i --rm '
                '--user=%(user)i:%(group)i '
                '--workdir=/var/spool/pype '
                '--volume=%(cwd)s:/var/spool/pype:rw') % docker_data

        for in_file in self.inputs:
            self.add_volume(in_file)
        for out_file in self.outputs:
            self.add_volume(out_file, output=True)
        volumes_files = list()
        if local_script is True:
            exec_file = self.cmd[0]
            self.add_volume(exec_file)
            self.replace_values_in_code(
                exec_file)
            # TODO, check the content of exec_file and rewrite it
            # replacing input/output file to bind volumes paths
            # As it's done now for the command line
            # NOTE: rewriting the code_file of CodeChunk is not elegant, but
            # it's 1st solution that came to mind without restructuring
            # the current structure of Command and CodeChunk
            # potentially, we could wrap CodeChunk inside Command, so in case
            # of volume binding in containers it will deal with changing the
            # argument and write the "right" code from the start
        for volume in self.volumes:
            for i in range(len(cmd)):
                if volume.path == self.cmd[i]:
                    cmd[i] = volume.bind_file
            if self.docker_runtime == 'udocker':
                volume.remove_mode()
            elif self.docker_runtime == 'singularity':
                volume.singularity_volume()
            volumes_files.append(volume.to_str())
        try:
            docker_image = self.namespace.first()
        except AttributeError:
            self.log.error('A namespace is required before '
                           'executing a Docker command')
            raise Exception('A namespace is required before '
                            'executing a Docker command')

        volumes_files = ' '.join(volumes_files)
        docker_cmd = '%s %s' % (docker_cmd, volumes_files)
        docker_cmd = '%s %s' % (docker_cmd, docker_image)
        docker_cmd = '%s %s' % (docker_cmd, ' '.join(cmd))

        self.log.info('Prepare Docker command %s' % docker_cmd)
        self.log.info('Replace %s with Docker command' % ' '.join(self.cmd))
        self.cmd = shlex.split(docker_cmd)

    def run(self, local_script=False):
        try:
            namespace = self.namespace.type
        except AttributeError:
            self.log.warning('A namespace is required before '
                             'executing a command, continuing '
                             'with namespace="path"')
            namespace = 'path'
        if namespace == 'docker':
            self.docker(local_script)
        elif namespace == 'env_module':
            module = get_module_cmd()
            for nm in self.namespace.list:
                self.log.info('Add env_module %s' % nm)
                module('add', nm)
        try:
            # Attempt to close the pipe if
            # the process was piped in earlier:
            # Ensure comunication of broken pipes
            self.procin.child_close()
        except AttributeError:
            pass
        self.log.info('Prepare %s command line' % self.name)
        self.log.info(' '.join(map(str, self.cmd)))
        self.log.info(
            'Execute %s with python subprocess.Popen' % self.name)
        self.proc = subprocess.Popen(
            self.cmd, stdin=self.stdin, stdout=self.stdout)
        self.stdout = self.proc.stdout

    def pipe_in(self, command, local_script=False):
        self.log.info('Pipe in %s in %s command' % (
            command.name, self.name))
        self.procin = command
        self.procin.run(local_script)
        self.stdin = self.procin.stdout

    def child_close(self):
        try:
            self.procin.stdout.close()
            self.log.info(
                'Close  %s stdout stream' % self.procin.name)
        except AttributeError:
            pass

    def close(self):
        if self.procin is not None:
            self.child_close()
        res = self.proc.communicate()
        self.log.info('Terminate %s' % self.name)
        return res

    def replace_values_in_code(self, code_file):
        code_lines = ''
        with open(code_file, 'rt') as code:
            for line in code:
                for volume in self.volumes:
                    line = line.replace(volume.path, volume.bind_file)
                code_lines += line
        with open(code_file, 'wt') as code:
            code.write(code_lines)
        os.chmod(code_file, 0o774)
