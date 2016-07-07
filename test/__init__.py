import os
from shutil import rmtree

tmp_dir = 'test/data/tmp'


try:
    rmtree(tmp_dir)
    os.mkdir(tmp_dir)
except OSError:
    os.mkdir(tmp_dir)
