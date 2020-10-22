BIO pype
========

Python framework to build, organize and standardize
bioinformatics tools and pipelines.

    The framework is built around the python
    `argparse <https://docs.python.org/2/library/argparse.html>`__
    module, and it is meant to be use on the command line to access
    configured tools and pipelines. 
    The system is quite customizable and provides basic
    methods to access to `Environment
    Modules <http://modules.sourceforge.net>`__,
    `Docker <http://www.docker.com>`__ and possible other container-based
    solution. It is possible to configure the pipelines to run with various
    queue implementations, such as `moab/torque <http://www.adaptivecomputing.com/>`__
    and similar systems.

Install
-------

**From Pypi**

::

    pip install bio_pype

**The development version from git**

::

    git clone https://bitbucket.org/ffavero/bio_pype
    cd bio_pype
    python setup.py test
    python setup.py install


Basic usage
-----------

Access first level modules:

::

    $ pype
    usage: pype [-p PROFILE] {pipelines,profiles,repos,snippets} ...

    Slim and simple framework to ease the managements of data, tools and pipelines in the computerome HPC

    positional arguments:
        pipelines       Workflows built by assembling pipelines and snippets
        profiles        Set of databases softwares and meta information
        repos           Management of pype modules
        snippets        Single tasks implementations

    optional arguments:
      -p PROFILE, --profile PROFILE
                        Select the profile. This will define things like
                        databases, reference genomes paths,specific version of
                        programs to loads and other similar configurations.
                        Default: default

    This is version 2.0.0 - Francesco Favero - 14 October 2020

Install Repos:
--------------

By default the repository of modules is empty.

To install a desired repository, list the available repository:

::

    $ pype repos list -a

Install a selected repository:

::

    $ pype repos install -f sequenza

More Details
------------

It is possible to pass local modules for snippets and profiles via
environment variables, An example with the package test modules:

::

    $ PYPE_SNIPPETS=test/data/snippets pype snippets
    error: too few arguments
    usage: pype snippets {reverse_fa,complement_fa,lower_fa,test} ...

    positional arguments:
      {reverse_fa,complement_fa,lower_fa,test}
        reverse_fa          reverse a fasta sequence
        complement_fa       lower case a fasta sequence
        lower_fa            lower case a fasta sequence
        test                test_snippets    

**Snippets**

The snippets are python modules that perform a given task:

::

    $ PYPE_SNIPPETS=test/data/snippets pype snippets test
    error: argument --test is required
    usage: pype snippets test --test TEST [-o OPT]

    optional arguments:
      --test TEST  Test metavar
      -o OPT       test option

::

    $ PYPE_SNIPPETS=test/data/snippets pype snippets test --test World
    Hello World

::

    $ PYPE_SNIPPETS=test/data/snippets pype snippets test --test mate -o Cheers
    Cheers mate

**Pipeline:**

The pipelines are yaml files tbat group any snippets or other pipelines,
with the desired dependency order.

::

    $ PYPE_SNIPPETS=test/data/snippets PYPE_PIPELINES=test/data/pipelines pype pipelines
    error: too few arguments
    usage: pype pipelines [--queue {echo,none}] {rev_compl_low_fa} ...

    positional arguments:
      {rev_compl_low_fa}
        rev_compl_low_fa   Reverse Complement Lower case a fasta

    optional arguments:
      --queue {msub,echo,none}
                            Select the queuing system to run the pipeline
      --log LOG             Path used to write the pipeline logs. Default working
                            directory.

The arguments for a pipeline are parsed on the fly from a YAML file,
which defines the tools and the flow of the execution:

::

    info:
      description: Reverse Complement Lower case a fasta
      date:        01/10/2020
      api: 2.0.0
    items:
      - name: lower_fa
        type: snippet
        arguments:
          - prefix: -i
            pipeline_arg: '%(complement_fa)s'
          - prefix: -o
            pipeline_arg: '%(output)s'
        dependencies:
          items:
            - name: complement_fa
              type: snippet
              arguments:
                - prefix: -i
                  pipeline_arg: '%(reverse_fa)s'
                - prefix: -o
                  pipeline_arg: '%(complement_fa)s'
              dependencies:
                items:
                  - name: reverse_fa
                    type: snippet
                    arguments:
                      - prefix: -i
                        pipeline_arg: '%(input_fa)s'
                      - prefix: -o
                        pipeline_arg: '%(reverse_fa)s'

resulting argparse interface:

::

    $ PYPE_SNIPPETS=test/data/snippets PYPE_PIPELINES=test/data/pipelines pype pipelines rev_compl_low_fa
    error: argument --complement_fa is required
    usage: pype pipelines rev_compl_low_fa --complement_fa COMPLEMENT_FA --output
                                           OUTPUT --reverse_fa REVERSE_FA
                                           --input_fa INPUT_FA

    optional arguments:
      --complement_fa COMPLEMENT_FA
                            complement_fa type: str
      --output OUTPUT       output type: str
      --reverse_fa REVERSE_FA
                            reverse_fa type: str
      --input_fa INPUT_FA   input_fa type: str

More details on `read the docs <http://bio-pype.readthedocs.io>`__