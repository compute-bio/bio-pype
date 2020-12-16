##
# cSpell:word pype Popen

import os
import sys
import yaml
import shlex
import subprocess
from pype.misc import generate_uid
from time import sleep
from distutils.spawn import find_executable


def yaml_dump(command, snippet_name, requirements, dependencies, log, profile):
    pype_exec = find_executable('pype')
    if pype_exec is None:
        pype_exec = '%s -m pype.commands' % sys.executable
    command = '%s --profile %s snippets --log %s %s' % (
        pype_exec, profile, log.__path__, command)
    run_id = generate_uid(10)[-10:]
    log.log.info('Queue yaml_dump, command: %s' % command)
    log.log.info('Queue yaml_dump, requirements: %s' % requirements)
    log.log.info('Queue yaml_dump, dependencies: %s' % dependencies)
    log.log.info('Queue yaml_dump, run ID: %s_%s' % (snippet_name, run_id))
    root_dir, base_name = os.path.split(log.__path__)
    yaml_file = os.path.join(root_dir, 'pipeline_runtime.yaml')
    if os.path.isfile(yaml_file):
        with open(yaml_file, 'rt') as pipeline_runtime:
            runtime = yaml.safe_load(pipeline_runtime)
    else:
        runtime = dict()
    runtime[run_id] = dict()
    runtime[run_id]['command'] = command
    runtime[run_id]['requirements'] = requirements
    runtime[run_id]['dependencies'] = dependencies
    with open(yaml_file, 'wt') as pipeline_runtime:
        yaml.dump(runtime, pipeline_runtime, default_flow_style=False)
    sleep(1)
    return(run_id)


class SnippetRuntime:
    '''
    Generate a yaml file with a token for each job, to keep track of
    dependencies and queue info, independently of the underlying queue
    engine used
    '''

    def __init__(self, command, log, profile):
        pype_exec = find_executable('pype')
        self.log = log
        if pype_exec is None:
            pype_exec = '%s -m pype.commands' % sys.executable
        self.command = '%s --profile %s snippets --log %s %s' % (
            pype_exec, profile, self.log.__path__, command)
        self.run_id = generate_uid(10)[-10:]
        self.runtime_dir = os.path.dirname(self.log.__path__)
        self.runtime_file = os.path.join(
            self.runtime_dir, 'pipeline_runtime.yaml')
        self.submit_attempts = 0
        self.sleep = 1

    def get_runtime(self, requirements, dependencies):
        if os.path.isfile(self.runtime_file):
            with open(self.runtime_file, 'rt') as pipeline_runtime:
                self.runtime = yaml.safe_load(pipeline_runtime)
        else:
            self.runtime = dict()
        self.runtime[self.run_id] = dict()
        self.runtime[self.run_id]['command'] = self.command
        self.runtime[self.run_id]['requirements'] = requirements
        self.runtime[self.run_id]['dependencies'] = dependencies

    def add_queue_id(self, id):
        self.runtime[self.run_id]['queue_id'] = id

    def add_queue_commands(self, commands):
        self.runtime[self.run_id]['queue_commands'] = commands

    def submit_queue(self, retry=1):
        submit_cmd = list()
        pipe_nr = 1
        self.log.log.info(
            'Process queue command line %s' % ' | '.join(
                self.runtime[self.run_id]['queue_commands']))
        for command in self.runtime[self.run_id]['queue_commands']:
            if pipe_nr <= 1:
                submit_cmd.append(
                    subprocess.Popen(
                        shlex.split(command), stdout=subprocess.PIPE))
            else:
                submit_cmd.append(
                    subprocess.Popen(
                        shlex.split(command), stdout=subprocess.PIPE,
                        stdin=submit_cmd[pipe_nr - 2].stdout))
            pipe_nr += 1
        out = submit_cmd[pipe_nr - 2].communicate()[0]
        out = out.strip().decode('UTF-8')
        self.runtime[self.run_id]['queue_id'] = out
        sleep(self.sleep)
        self.submit_attempts += 1
        if out is '' and self.submit_attempts <= retry:
            self.log.log.info(
                'New attempt to submit the job on the queue, %i' % retry + 1)
            self.submit_queue(retry)
        self.log.log.info('Command result with job ID: %s' % out)

    def queue_depends(self):
        dependencies = list()
        for dep in self.runtime[self.run_id]['dependencies']:
            dependencies.append(self.runtime[dep]['queue_id'])
        return dependencies

    def commit_runtime(self):
        if self.runtime_file:
            with open(self.runtime_file, 'wt') as pipeline_runtime:
                yaml.dump(
                    self.runtime, pipeline_runtime, default_flow_style=False)

    def change_sleep(self, sleep_sec):
        self.sleep = sleep_sec
