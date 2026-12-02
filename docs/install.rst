.. index:: Get started

.. _getting_started:

Getting Started
===============

Requirements
------------

Bio-Pype requires:

- Python 3.12 or later
- The Python dependencies, installed automatically with pip
- For most workflows, something to run their tools in: a container runtime
  (docker or singularity) and/or conda. Which one a workflow needs is decided
  by its profile, not by Bio-Pype. Bio-Pype calls ``docker`` and ``conda`` by
  default; if you use singularity, mamba or micromamba instead, say so::

      export PYPE_DOCKER=singularity
      export PYPE_CONDA=mamba

  See :ref:`configuration` to make that permanent.

Installation
------------

Using Virtual Environments
^^^^^^^^^^^^^^^^^^^^^^^^^^
We strongly recommend using virtual environments::

    python -m venv bio_pype_env
    source bio_pype_env/bin/activate

From PyPI
^^^^^^^^^
For most users, installing from PyPI is recommended::

    pip install --pre bio-pype

.. note::

   ``--pre`` is needed because the 2.1.0 series is published as release
   candidates. Without it pip installs the last stable release, 1.x, which
   cannot run 2.1.0 workflows. It will no longer be needed once 2.1.0 is
   released.

From Source
^^^^^^^^^^^
For latest features or development::

    pip install git+https://codeberg.org/bio-pype/bio-pype.git

.. tip::

   New to Bio-Pype? :ref:`first_run` walks through a complete run of a small
   example workflow that needs no reference data.

Quick Start: Using Workflows from the Registry
----------------------------------------------

The fastest way to get started is to install a workflow from the registry.
No manual directory setup is required.

1. **Sync the registry** to discover available workflows::

    pype registry sync

2. **Search for workflows**::

    pype registry search

3. **Install a workflow** (replace ``somatic`` with any workflow name from the
   search)::

    pype registry install somatic

4. **Set PYPE_MODULES** to activate the installed workflow. Use
   ``pype registry path`` to get the path for a specific version::

    export PYPE_MODULES=$(pype registry path somatic==2026.03.11-1)

5. **Set up your execution profile** (the profile stores paths to reference
   data, software, and system settings).

   If the workflow ships a profile **spec** (a ``.yaml.spec`` file), let Bio-Pype
   fetch and build everything for you, with no manual editing needed. The
   flags after the profile name belong to the spec, so they differ per
   workflow; ``pype profiles build hg38 --help`` lists them::

    pype profiles build hg38 --ref_dir /data/references

   Otherwise, edit an existing profile to point at resources you already have::

    pype profiles edit hg38

6. **Run a pipeline**. ``pype run`` lists the pipelines the workflow offers,
   and ``pype run <pipeline> --help`` the arguments one takes::

    pype --profile hg38 run --queue parallel <pipeline> \
        --sample sample_name --project_dir /scratch/project

   Name the queue: without ``--queue`` the run goes to ``dry_run``, which
   registers the jobs and executes nothing.

When a spec is available, :ref:`building_profiles` is the recommended path,
since it downloads and builds the reference files and pulls the software
automatically, so you can skip ``pype profiles edit`` entirely. For pipeline
execution options, see
:ref:`run`.

Manual Setup (Advanced)
-----------------------

If you are developing your own workflows rather than installing from the
registry, create a directory structure for your snippets, pipelines, and
profiles, then point bio-pype to them via configuration:

1. Create module directories::

    mkdir -p ~/bio_pype_modules/{snippets,pipelines,profiles}

2. Create configuration file ``~/.bio_pype/config``::

    PYPE_MODULES=~/bio_pype_modules

Alternatively, point to individual directories::

    PYPE_SNIPPETS=~/bio_pype_modules/snippets
    PYPE_PIPELINES=~/bio_pype_modules/pipelines
    PYPE_PROFILES=~/bio_pype_modules/profiles

For detailed configuration options, see :ref:`configuration`.

.. _virtualenv: https://virtualenv.pypa.io
.. _python package index: https://pypi.org
