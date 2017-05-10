from setuptools import setup
import sys

from pype import __version__

VERSION = __version__.VERSION
DATE = __version__.DATE
AUTHOR = __version__.AUTHOR
MAIL = __version__.MAIL
WEBSITE = __version__.WEBSITE

install_requires = ['PyYAML', 'psutil']

if sys.version_info < (2, 7):
    raise Exception('bio_pype requires Python 2.7 or higher.')

try:
    import argparse
except ImportError:
    install_requires.append('argparse')

setup(
    name='bio_pype',
    version=VERSION,
    description='Managements of tools and easy creation of pipelines in the computerome nodes.',
    long_description=open('README.md').read(),
    author=AUTHOR,
    author_email=MAIL,
    url=WEBSITE,
    license='GPLv3',
    packages=['pype', 'pype.modules', 'pype.snippets',
              'pype.profiles', 'pype.pipelines', 'pype.queues',
              'pype.utils'],
    test_suite='test',
    package_data={'pype': ['*.yaml'], 'pype.profiles': ['*.yaml'],
                  'pype.pipelines': ['*.yaml']},
    entry_points={
        'console_scripts': ['pype = pype.commands:main']
    },
    install_requires=install_requires,
    classifiers=[
        'Development Status :: 3 - Alpha',
        'Intended Audience :: Developers',
        'Intended Audience :: Science/Research',
        'Operating System :: OS Independent',
        'Programming Language :: Python',
        'Topic :: Scientific/Engineering',
    ],
    keywords='bioinformatics'
)
