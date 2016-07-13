from time import sleep
import shlex
import subprocess


def submit(command, requirements, dependencies, log, profile):
    command = 'python -m pype.commands --profile %s snippets --log %s %s' % (
        profile, log.__path__, command)
    log.log.info('Command: %s' % command)
    log.log.info('Requirements: %s' % requirements)
    log.log.info('Dependencies: %s' % dependencies)
    echo = command
    echo = shlex.split(echo)
    echo_proc = subprocess.Popen(echo, stdout=subprocess.PIPE)
    out = echo_proc.communicate()[0]
    sleep(1)
    # return(out.strip())
