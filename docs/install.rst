.. index:: Get started

Getting Started
=============

Requirements
-----------

Bio-pype requires:

- Python 3.4 or later
- PyYAML for configuration parsing
- psutil for resource management
- semantic-version for version handling

.. note::
   While earlier versions supported Python 2.7, Bio-pype now requires Python 3
   following Python 2's end-of-life in January 2020.

Installation
-----------

Using Virtual Environments
^^^^^^^^^^^^^^^^^^^^^^
We strongly recommend using virtual environments::

    python -m venv bio_pype_env
    source bio_pype_env/bin/activate

From PyPI
^^^^^^^^
For most users, installing from PyPI is recommended::

    pip install bio-pype

From Source
^^^^^^^^^
For latest features or development::

    git clone https://codeberg.org/bio-pype/bio-pype
    cd bio-pype
    python -m unittest discover
    pip install .

Basic Setup
---------

1. Create configuration directory::

    mkdir -p ~/.bio_pype

2. Create minimal configuration::

    cat > ~/.bio_pype/config << EOF
    PYPE_SNIPPETS=~/bio_pype_modules/snippets
    PYPE_PIPELINES=~/bio_pype_modules/pipelines
    PYPE_PROFILES=~/bio_pype_modules/profiles
    EOF

3. Create module directories::

    mkdir -p ~/bio_pype_modules/{snippets,pipelines,profiles}

First Steps
---------

Try your first snippet (see :ref:`simple_snippet`):

1. Configure your environment
2. Create a Profile
3. Write a test snippet
4. Run the snippet and verify the output

For detailed configuration, see :ref:`configuration`.
For profile setup, see :ref:`profiles`.

.. _virtualenv: https://virtualenv.pypa.io
.. _python package index: https://pypi.org
