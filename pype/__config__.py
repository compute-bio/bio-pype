import os
import sys

PYPE_SNIPPETS = os.environ.get('PYPE_SNIPPETS')
PYPE_PROFILES = os.environ.get('PYPE_PROFILES')
PYPE_PIPELINES = os.environ.get('PYPE_PIPELINES')
PYPE_QUEUES = os.environ.get('PYPE_QUEUES')
PYPE_NCPU = os.environ.get('PYPE_NCPU')
PYPE_MEM = os.environ.get('PYPE_MEM')

if PYPE_SNIPPETS:
    base, name = os.path.split(os.path.normpath(PYPE_SNIPPETS))
    sys.path.append(base)
    pype_snippets = __import__(name)
    PYPE_SNIPPETS = pype_snippets
else:
    import pype.snippets
    PYPE_SNIPPETS = pype.snippets

if PYPE_PROFILES:
    base, name = os.path.split(os.path.normpath(PYPE_PROFILES))
    sys.path.append(base)
    pype_profiles = __import__(name)
    PYPE_PROFILES = pype_profiles
else:
    import pype.profiles
    PYPE_PROFILES = pype.profiles

if PYPE_PIPELINES:
    base, name = os.path.split(os.path.normpath(PYPE_PIPELINES))
    sys.path.append(base)
    pype_pipelines = __import__(name)
    PYPE_PIPELINES = pype_pipelines
else:
    import pype.pipelines
    PYPE_PIPELINES = pype.pipelines


if PYPE_QUEUES:
    base, name = os.path.split(os.path.normpath(PYPE_QUEUES))
    sys.path.append(base)
    pype_queues = __import__(name)
    PYPE_QUEUES = pype_queues
else:
    import pype.queues
    PYPE_QUEUES = pype.queues
