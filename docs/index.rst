CPM pypeline
============

A simple and lightweight python framework to organize bioinformatics analyses on the `Computerome HPC`_.

The framework is build upon the `Environment Modules`_ and the `moab/torque`_ queing system.

In a nutshell:
-------------

The package is taking advantage of the :py:mod:`argparse` module to organize and document the executables modules and the configurations.

The framework offer a way to extend the available programs and configuration by adding files to a folder.

Bioinformatics program ofter require a long list of parameter, specifying genome files, indexes, database, temporary folder.
The analysis results are typical complicate to summarize, and it is not a trivial task to determine repitibility with different software version.

This framework try to address those problems by offering the configuration of set of programs and files in various profile, and a simple way to wrap bioinformatics tools in python scripts.

Example of a profile:
   .. code-block:: yaml

        files:
           genome_fa:    /home/databases/sanger/PanCancer/hs37d5/genome.fa
           genome_fa_gz: /home/databases/sanger/PanCancer/hs37d5/genome.fa.gz

        programs:
           samtools_0:
              - samtools
              - 0.1.19
example of loading profile in the framework:
   .. code-block:: python
      :emphasize-lines: 4,6,7

      from pype.modules.profiles import get_profiles
      from pype.env_modules import get_module_cmd

      profile       = get_profiles({})[profile]
      module = get_module_cmd()
      module('add', "/".join(map(str, profile.programs['samtools_0'])))
      genome = profile.files['genome_fa_gz']

Contents:

.. toctree::
   :maxdepth: 2



Indices and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`


.. _Computerome HPC: https://computerome.dtu.dk
.. _Environment Modules: http://modules.sourceforge.net
.. _moab/torque: http://www.adaptivecomputing.com/
#[4]: https://virtualenv.pypa.io
