import shlex
import subprocess

class Job:
    def __init__(self, command=None, method='msub'):
        self.commands = command
        self.method = [method, '-e', '/dev/null', '-o', '/dev/null']
    def launch(self):
        echo = ['echo',  '%s' % self.commands]
        echo = shlex.split(' '.join(echo))
        exec_echo = shlex.split(' '.join(self.method))
        echo_proc = subprocess.Popen(echo, stdout=subprocess.PIPE)
        exec_proc = subprocess.Popen(exec_echo, stdin=echo_proc.stdout, stdout=subprocess.PIPE)
        echo_proc.stdout.close()
        out = exec_proc.communicate()[0]
        print out.strip()

#jj = Job("pype snippets test -o cheers --test mate")
#jj.launch()



def xmsub(cmd, name, output_err='/dev/null',
          output_out='/dev/null', dir_exec=None,
          depends=None, queue=None, partition=None,
          walltime=None, ncpu=None, mem=None):
    '''
    Helps with the xmsub queue system... nothing special
    '''
    if not name:
        sys.exit('Any xmsub processes might have a name... something went wrong')
    lparms = []
    if mem:
        lparms.append('mem=' + str(mem))
    if walltime:
        lparms.append('walltime=' + str(walltime))
    if depends:
        lparms.append('depend=' + str(depends))
    if ncpu:
        lparms.append('procs=' + str(ncpu))
    if partition:
        lparms.append('partition=' + str(partition))
        if partition == 'uv':
            lparms.append('flags=sharedmem')
    xmsub = ['/usr/local/bin/xmsub']
    xmsub.append('-N')
    xmsub.append(str(name))
    if queue:
        xmsub.append('-q')
        xmsub.append(str(queue))
    if dir_exec:
        xmsub.append('-d')
        xmsub.append(str(dir_exec))
    xmsub.append('-o')  # no STDIN output file in working dir
    xmsub.append('/dev/null')  # no STDIN output file in working dir
    xmsub.append('-e')  # no STDIN error file in working dir
    xmsub.append('/dev/null')  # no STDIN error file in working dir
    xmsub.append('-ro')
    xmsub.append(output_out)
    xmsub.append('-re')
    xmsub.append(output_err)
    if lparms != []:
        xmsub.append('-l')
        xmsub.append(','.join(lparms))
    xmsub.append('-r')
    xmsub.append('y')
    xmsub.append('-de')
    xmsub.append('"' + cmd + '"')
    return xmsub
