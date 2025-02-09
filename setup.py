import os
from setuptools import setup

def read_version():
    version_file = os.path.join(
        os.path.dirname(__file__),
        'pype',
        '__version__.py'
    )
    with open(version_file, 'r') as f:
        exec(f.read())
        return locals()['VERSION']

setup(version=read_version())
