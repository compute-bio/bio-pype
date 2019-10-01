##
# Testing a wrapper around python subprocess that works
# seamingless with standard path based installations,
# env_modules, docker or any docker-like userpace runners
# (udocker singularity and so on)

# testing a classic pipe bwa mem to  samtools sort

# Chanlenges: docker needs to mount directory to share the
# ref index between the host and docker, and similarly for the
# output file

# Need an abstraction layer that creates different command for
# different eviroment type

# Using docker containers from biocontainers:
# samtools: biocontainers/samtools:v1.7.0_cv4
# bwa: biocontainers/bwa:v0.7.15_cv4
#

# Base command:
# bwa mem /Users/lgq442/src/bio_pype/test/data/files/fasta/subset.fa.gz \
#         /Users/lgq442/src/bio_pype/test/data/files/fastq/testt_1.fq.gz \
#         /Users/lgq442/src/bio_pype/test/data/files/fastq/testt_2.fq.gz \
#    |  samtools sort -@ 2 -O bam -o \
#         /Users/lgq442/src/bio_pype/test/data/files/bam/testt.bam \
#    && samtools index /Users/lgq442/src/bio_pype/test/data/files/bam/testt.bam

# Docker-like command with cwltool:
'''
docker \
    run \
    -i \
    --volume=/tmp/tmp0Kod0A:/var/spool/cwl:rw \
    --volume=/tmp/tmpwnkkj3:/tmp:rw \
    --volume=/full/path/file/in/host/foo.txt:/var/lib/cwl/<random_hash>/foo.txt:ro
    --volume=/full/path/other/file/in/host/bar.txt:/var/lib/cwl/<random_hash2>/bar.txt:ro
    --workdir=/var/spool/cwl \
    --read-only=true \
    --user=1013:1013 \
    --rm \
    --env=TMPDIR=/tmp \
    --env=HOME=/var/spool/cwl \
    --memory=16384m \
    docker_image:tag \
    command_line --with args
'''


import subprocess
import shlex
import shutil
import tempfile
from copy import copy
from datetime import datetime
from glob import glob
from hashlib import sha256
import os
try:
    from pype.env_modules import get_module_cmd
except:
    pass

class Command:

    def __init__(self, cmd, runtime=None, log=None):
        self.cmd = shlex.split(cmd)
        self.runtype = runtime
        self.stdin = subprocess.PIPE
        self.stdout = subprocess.PIPE
        self.procin = None

    def run(self):
        print(self.cmd)
        self.proc = subprocess.Popen(
            self.cmd, stdin=self.stdin, stdout=self.stdout)
        self.stdout = self.proc.stdout

    def pipe_in(self, command):
        self.procin = command
        self.procin.run()
        self.stdin = self.procin.stdout

    def close(self):
        try:
            self.procin.stdout.close()
        except AttributeError:
            pass
        return self.proc.communicate()

'''
bwa_cmd = ('bwa mem '
           '/Users/lgq442/src/bio_pype/test/data/files/fasta/subset.fa.gz'
           ' /Users/lgq442/src/bio_pype/test/data/files/fastq/testt_1.fq.gz'
           ' /Users/lgq442/src/bio_pype/test/data/files/fastq/testt_2.fq.gz')
sort_cmd = ('samtools sort -@ 2 -O bam -o '
            '/Users/lgq442/src/bio_pype/test/data/files/bam/testt.bam')
index_cmd = ('samtools index '
             '/Users/lgq442/src/bio_pype/test/data/files/bam/testt.bam')

bwa = Command(bwa_cmd)
sort = Command(sort_cmd)
index = Command(index_cmd)

sort.pipe_in(bwa)
sort.run()
sort.close()
index.run()
index.close()

with open(
    '/Users/lgq442/src/bio_pype/test/data/files/bam/testt_unsort.bam',
    'wb') as bam_out:
    bwa2 = Command(bwa_cmd)
    bwa2.stdout = bam_out
    bwa2.run()
    bwa2.close()

'''


class Docker(Command):

    def __init__(self, cmd, runtime=None, log=None):
        self.cmd = shlex.split(cmd)
        self.runtype = runtime
        self.stdin = subprocess.PIPE
        self.stdout = subprocess.PIPE
        self.procin = None
        self.inputs = list()
        self.outputs = list()
        self.volumes_bind = list()
        self.uid = os.geteuid
        self.gid = os.getegid
        self.docker_cwd = None
        self.docker_cmd = None
        self.cmd2 = None
        self.conatainer = None

    def add_container(self, container):
        self.conatainer = container

    def add_output(self, out_file, mode='rw'):
        output_dir = os.path.dirname(out_file)
        if output_dir not in self.outputs:
            self.outputs.append(output_dir)
            prefix = '/var/lib/pype'
            now = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
            uid = '%s%s' % (now, output_dir)
            random = sha256(uid.encode('utf-8')).hexdigest()
            bind_volume = os.path.join(
                prefix, random, os.path.basename(output_dir))
            bind_file = os.path.join(
                bind_volume, os.path.basename(out_file))
            self.add_volume(
                out_file, output_dir, bind_file, bind_volume, mode)

    def add_volume(self, file_arg, file_path, file_bind, volume, mode):
        for i in range(len(self.volumes_bind)):
            path_a = self.volumes_bind[i]['file']
            if (in_directory(path_a, file_path)):
                bind_file_i = os.path.join(
                    volume, os.path.basename(path_a))
                #print(file_path, path_a, bind_file_i)
                self.volumes_bind[i]['bind_file'] = bind_file_i
                self.volumes_bind[i]['bind_volume'] = bind_file_i
            elif (in_directory(file_path, path_a)):
                bind_file_i = os.path.join(
                    self.volumes_bind[i]['bind_volume'],
                    os.path.basename(file_path))
                file_bind = bind_file_i
                volume = bind_file_i

        self.volumes_bind.append(
            {
                'cmd_arg': file_arg,
                'file': file_path,
                'bind_file': file_bind,
                'bind_volume': volume,
                'mode': mode
            }
        )

    def add_input(self, in_file, match='exact', mode='ro', random=None):
        if random is None:
            now = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
            uid = '%s%s' % (now, in_file)
            random = sha256(uid.encode('utf-8')).hexdigest()
        if match == 'recursive':
            inputs = glob('%s*' % in_file)
            for in_file in inputs:
                self.add_input(in_file, 'exact', mode, random)
        elif in_file not in self.inputs:
            self.inputs.append(in_file)
            prefix = '/var/lib/pype'
            bind_file = os.path.join(
                prefix, random, os.path.basename(in_file))
            self.add_volume(
                in_file, in_file, bind_file, bind_file, mode)

    def check_file_cmd(self, f):
        for i in range(len(self.cmd2)):
            if f['cmd_arg'] == self.cmd2[i]:
                self.cmd2[i] = f['bind_file']

    def docker(self, docker='docker', tmp='/tmp'):
        volumes_files = list()
        data = {
            'user': self.uid(),
            'group': self.gid(),
            'docker': docker
        }
        self.docker_cmd = shlex.split(
            ('%(docker)s run -i --rm '
             '--user=%(user)i:%(group)i '
             '--workdir=/var/spool/pype') % data)
        self.docker_cwd = tempfile.mkdtemp(dir=tmp)
        self.cmd2 = copy(self.cmd)
        if os.path.basename(docker) == 'udocker':
            for volume in self.volumes_bind:
                self.check_file_cmd(volume)
                volumes_files.append(
                    '--volume=%(host_file)s:%(docker_file)s' % {
                        'host_file': volume['file'],
                        'docker_file': volume['bind_volume']
                    }
                )
            main_volume = shlex.split(
                '--volume=%s:/var/spool/pype' % self.docker_cwd)
        else:
            for volume in self.volumes_bind:
                self.check_file_cmd(volume)
                volumes_files.append(
                    '--volume=%(host_file)s:%(docker_file)s:%(mode)s' % {
                        'host_file': volume['file'],
                        'docker_file': volume['bind_volume'],
                        'mode': volume['mode']
                    }
                )
            main_volume = shlex.split(
                '--volume=%s:/var/spool/pype:rw' % self.docker_cwd)            
        volumes_files = shlex.split(' '.join(volumes_files))
        self.docker_cmd += main_volume
        self.docker_cmd += volumes_files
        self.docker_cmd += shlex.split(self.conatainer)
        self.docker_cmd += self.cmd2
        print(' '.join(self.docker_cmd))
        self.cmd = self.docker_cmd

    def run(self):
        try:
            docker = os.environ['PYPE_DOCKER']
        except KeyError:
            docker = 'docker'
        self.docker(docker)
        self.proc = subprocess.Popen(
            self.cmd, stdin=self.stdin, stdout=self.stdout)
        self.stdout = self.proc.stdout

    def close(self):
        try:
            self.procin.stdout.close()
        except AttributeError:
            pass
        comm = self.proc.communicate()
        shutil.rmtree(self.docker_cwd)
        try:
            shutil.rmtree(self.procin.docker_cwd)
        except AttributeError:
            pass



def in_directory(path_a, path_b):
    path_b = os.path.join(os.path.realpath(path_b), '')
    path_a = os.path.realpath(path_a)
    return os.path.commonprefix([path_a, path_b]) == path_b


fasta = os.path.realpath('test/data/files/fasta/subset.fa.gz')
fastq1 = os.path.realpath('test/data/files/fastq/testt_1.fq.gz')
fastq2 = os.path.realpath('test/data/files/fastq/testt_2.fq.gz')
bam_out = os.path.realpath('test/data/files/bam/testt.bam')

bwa_cmd = 'bwa mem %s %s %s' % (fasta, fastq1, fastq2)
sort_cmd = 'samtools sort -@ 2 -O bam -o %s' % bam_out
index_cmd = 'samtools index %s' % bam_out

'''
bwa = Docker(bwa_cmd)
index = Docker(index_cmd)
sort = Docker(sort_cmd)

bwa.add_input(fastq1)
bwa.add_input(fastq2)
bwa.add_input(fasta, 'recursive')
sort.add_output(bam_out)
index.add_input(bam_out)
index.add_output('%s.bai' % bam_out)

bwa.add_container('biocontainers/bwa:v0.7.15_cv4')
sort.add_container('biocontainers/samtools:v1.7.0_cv4')
index.add_container('biocontainers/samtools:v1.7.0_cv4')


sort.pipe_in(bwa)
sort.run()
sort.close()
index.run()
index.close()
'''

# Env modules

class EnvCommand(Command):

    def __init__(self, cmd, runtime=None, log=None):
        self.cmd = shlex.split(cmd)
        self.runtype = runtime
        self.stdin = subprocess.PIPE
        self.stdout = subprocess.PIPE
        self.procin = None
        self.namespaces = list()

    def add_namespace(self, nm):
        self.namespaces.append(nm)


    def run(self):
        print(self.cmd)
        module = get_module_cmd()
        for nm in self.namespaces:
            module('add', nm)
        self.proc = subprocess.Popen(
            self.cmd, stdin=self.stdin, stdout=self.stdout)
        self.stdout = self.proc.stdout


bwa = EnvCommand(bwa_cmd)
index = EnvCommand(index_cmd)
sort = EnvCommand(sort_cmd)

bwa.add_namespace('tools')
bwa.add_namespace('bwa/0.7.15')
sort.add_namespace('tools')
sort.add_namespace('samtools/1.9')
index.add_namespace('tools')
index.add_namespace('samtools/1.9')
sort.pipe_in(bwa)
sort.run()
sort.close()
index.run()
index.close()
