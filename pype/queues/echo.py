from time import sleep
import shlex
import subprocess


def submit(command, requirements, dependencies):
    print(command, requirements,  dependencies)
    echo = 'echo %s' % command
    echo = shlex.split(echo)
    echo_proc = subprocess.Popen(echo, stdout=subprocess.PIPE)
    out = echo_proc.communicate()[0]
    sleep(1)    
    #return(out.strip())