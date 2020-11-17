##
# cSpell:word pype, repos, ncpu

import os
from pype.misc import try_import


def load_config(config_file):
    res = dict()
    if os.path.isfile(config_file):
        with open(config_file, 'rt') as config:
            for line in config:
                if line.startswith('#'):
                    continue
                else:
                    key, val = line.split('=')
                    res[key.strip()] = val.strip()
    print(res)
    return res


home_dir = os.path.expanduser('~')
pype_home = os.path.join(
    home_dir, '.bio_pype')
pype_config = os.path.join(
    pype_home, 'config')

conf_dict = load_config(pype_config)

PYPE_MODULES_PATH = os.environ.get('PYPE_MODULES')
PYPE_SNIPPETS_PATH = os.environ.get('PYPE_SNIPPETS')
PYPE_PROFILES_PATH = os.environ.get('PYPE_PROFILES')
PYPE_PIPELINES_PATH = os.environ.get('PYPE_PIPELINES')
PYPE_QUEUES_PATH = os.environ.get('PYPE_QUEUES')
PYPE_REPOS_PATH = os.environ.get('PYPE_REPOS')
PYPE_NCPU = os.environ.get('PYPE_NCPU')
PYPE_MEM = os.environ.get('PYPE_MEM')
PYPE_TMP = os.environ.get('PYPE_TMP') 
PYPE_LOGDIR = os.environ.get('PYPE_LOGDIR')
PYPE_DOCKER = 'docker'
PYPE_SINGULARITY_HOME = None

if PYPE_TMP is None:
    PYPE_TMP = '/tmp'

PYPE_SNIPPETS = None
PYPE_PROFILES = None
PYPE_PIPELINES = None 
PYPE_QUEUES = None
PYPE_REPOS = None


def get_default_base():
    base, name = os.path.split(
            os.path.abspath(__file__))
    return base


DEFAULT_PYPE_MODULES_PATH = os.path.join(
    get_default_base(), 'pype_modules')


def import_or_default(module_path, module_name, default_base):
    if module_path:
        base, name = os.path.split(
            os.path.abspath(module_path))
        mod = try_import(base, name)
    else:
        mod = try_import(default_base, module_name)
    return mod


if PYPE_MODULES_PATH:
    pype_snippets = try_import(PYPE_MODULES_PATH, 'snippets')
    pype_profiles = try_import(PYPE_MODULES_PATH, 'profiles')
    pype_pipelines = try_import(PYPE_MODULES_PATH, 'pipelines')
    pype_queues = try_import(PYPE_MODULES_PATH, 'queues')
    PYPE_SNIPPETS = pype_snippets
    PYPE_PROFILES = pype_profiles
    PYPE_PIPELINES = pype_pipelines
    PYPE_QUEUES = pype_queues
else:
    PYPE_SNIPPETS = import_or_default(
        PYPE_SNIPPETS_PATH, 'snippets', DEFAULT_PYPE_MODULES_PATH)
    PYPE_PROFILES = import_or_default(
        PYPE_PROFILES_PATH, 'profiles', DEFAULT_PYPE_MODULES_PATH)
    PYPE_PIPELINES = import_or_default(
        PYPE_PIPELINES_PATH, 'pipelines', DEFAULT_PYPE_MODULES_PATH)
    PYPE_QUEUES = import_or_default(
        PYPE_QUEUES_PATH, 'queues', DEFAULT_PYPE_MODULES_PATH)

if PYPE_REPOS_PATH:
    if not os.path.isfile(PYPE_REPOS_PATH):
        raise Exception('File %s does not exits' % PYPE_REPOS)
else:
    PYPE_REPOS = os.path.join(
        DEFAULT_PYPE_MODULES_PATH, 'repos.yaml')
