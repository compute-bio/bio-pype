BIO Pype
============

A simple and lightweight python framework to organize bioinformatics
analyses.

The framework is designed to run in the `Computerome HPC`_ system,
so it is build to use the `Environment Modules`_ and the
`moab/torque`_ queuing system, but it is not limited to that.

Motivation:
___________

Bioinformatics tasks require a long list of parameters, genome files,
indexes, database, results of previous analyses...
Many options are generally fixed constants depending on the genome
assembly version or organism, other parameters (eg variants
databases and annotations) may depend on the selected build/organism,
and on top of this the software is updated and replaced very rapidly.
All in all it is not trivial to keep records of version of tools and
databases to guarantee repeatability of analysis, or easily update
the resources.

This framework try to facilitate the management of sources and
programs by offering the organization of sets of programs and files
in various profiles (in a very minimalistic YAML files), a simple
way to wrap bioinformatics tools in python scripts and run them in
a coordinate manner, managing results and dependencies.


Quick Intro
___________

.. toctree::
   :maxdepth: 2

   quick

Installation
____________

.. toctree::
   :maxdepth: 2

   install

Usage
___________

.. toctree::
   :maxdepth: 2

   usage


API reference
_____________

.. toctree::
   :maxdepth: 2

   snippets
   pipelines
   profiles


Indexes and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`


.. _Computerome HPC: https://computerome.dtu.dk
.. _Environment Modules: http://modules.sourceforge.net
.. _moab/torque: http://www.adaptivecomputing.com
