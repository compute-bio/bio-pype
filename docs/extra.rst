.. index:: Overview

Available modules:
==================

Browse and install available modules
____________________________________

There are available set of snippets and pipelines. You can access the
list of repository and manage the installed modules with the `repos`
subcommand


.. command-output:: pype repos
  :returncode: 0


To currenlty available sets are:

.. command-output:: pype repos list
  :returncode: 0


Overview of the framework
_________________________

The framework is heavily based on the python :py:mod:`argparse` module
aiming for a self explanatory use of the main command line
interface: **pype**.

The management of tools version and sources (assembly/organisms)
is organized in *profiles* files.

.. code-block:: bash

    $ pype profiles
    usage: pype profiles {info,check}

    positional arguments:
    {info,check}
    info        Retrieve details from available profiles
    check       Check if a profile is valid

   $ pype profiles info --all
        default:          Default profile b37 from 1k genome project
        hg19:             Profile for the UCSC hg19 assembly
        hg38:             Profile for the hg38 assembly human genome

Each profile is defined by a YAML file, an example:

.. literalinclude:: ../test/data/profiles/test.yaml
   :language: yaml



Each tools is wrapped into a *snippets*, which is designed to use programs and  
reference files specified in the selected profile.


.. code-block:: bash

    $ pype snippets
    error: too few arguments
    usage: pype snippets [--log LOG]
                    {biobambam_merge,mutect,bwa_mem,freebayes}
                    ...

    positional arguments:
    {biobambam_merge,mutect,bwa_mem,freebayes}
    biobambam_merge     Mark duplicates and merge BAMs with biobambam
    mutect              Call germline and somatic variants with mutect
    oncotator           Annotate various file format with Oncotator
    bwa_mem             Align fastQ file with the BWA mem algorithm
    freebayes           A haplotype-based variant detector



The tools can be chained and combined one-another within a YAML files
(*pipelines*), which specify dependencies and input files.
The `pipeline` is parsed in a way to provide command line options.

.. code-block:: bash

    $ pype pipelines
    error: too few arguments
    usage: pype pipelines [--queue {msub,echo,none}] [--log LOG]
                     {bwa,freebayes,mutect,bwa_mem}
                     ...

    positional arguments:
    {bwa,delly,freebayes,mutect,bwa_mem}
    bwa                 Align with bwa mem, merge different lanes and
                        performs various QC stats
    freebayes           Freebayes pipeline from Fastq to VCF
    mutect              Mutect from fastq files
    bwa_mem             Align with bwa mem and performs QC stats

    optional arguments:
    --queue {msub,echo,none}
                       Select the queuing system to run the pipeline
    --log LOG          Path used to write the pipeline logs. Default
                       working directory.