from setuptools import setup
import sys

install_requires = ['PyYAML']

if sys.version_info < (2, 7):
   raise Exception('cpm_pypeline requires Python 2.7 or higher.')

try:
   import argparse
except ImportError:
   install_requires.append('argparse')

setup(
   name='cpm_pypeline',
   version='0.0.1',
   description='Managements of tools and easy creation of pipelines in the computerome nodes.',
   long_description=open('README.rst').read(),
   author='Francesco Favero',
   author_email='francesco.favero@bric.ku.dk',
   url='computerome.cbs.dtu.dk',
   license='GPLv3',
   packages=['pype', 'pype.modules', 'pype.snippets', 'pype.profiles', 'pype.pipelines'],
   test_suite = 'test',
   entry_points = {
      'console_scripts': ['pype = pype.commands:main']
   },
   install_requires=install_requires,
   classifiers = [
      'Development Status :: 3 - Alpha',
      'Intended Audience :: Developers',
      'Intended Audience :: Science/Research',
      'Operating System :: OS Independent',
      'Programming Language :: Python',
      'Topic :: Scientific/Engineering',
   ],
   keywords='bioinformatics'
)
