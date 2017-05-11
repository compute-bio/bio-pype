import os
from shutil import rmtree

test_dir = 'test/data'
tmp_dir = os.path.join(test_dir, 'tmp')

test_profiles_dir = os.path.join(test_dir, 'profiles')
test_snippets_dir = os.path.join(test_dir, 'snippets')
test_pipelines_dir = os.path.join(test_dir, 'pipelines')
test_queues_dir = os.path.join(test_dir, 'queues')

os.environ['PYPE_PROFILES'] = test_profiles_dir
os.environ['PYPE_SNIPPETS'] = test_snippets_dir
os.environ['PYPE_PIPELINES'] = test_pipelines_dir
os.environ['PYPE_QUEUES'] = test_queues_dir

try:
    rmtree(tmp_dir)
    os.mkdir(tmp_dir)
except OSError:
    os.mkdir(tmp_dir)
