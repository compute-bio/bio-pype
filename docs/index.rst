CPM pypeline
============

A simple and lightweight python framework to organize bioinformatics analyses on the `Computerome HPC`_.

The framework is build to use the `Environment Modules`_ and the `moab/torque`_ queuing system.

Aims:
_____

Bioinformatics programs ofter require a long list of parameters. To name some: genome files, indexes, database, results of previous analyses. The options often depends on many factors (eg: genome version/organism). 
The analysis results are typical complicate to summarize, and it is not a trivial task to determine repeatability with different software version, or updated databases/sources.

This framework try to make easier the management of sources and programs by offering the organization of sets of programs and files in various profile (in a very minimalistic yaml files), and a simple way to wrap bioinformatics tools in python scripts.


Quick Intro
-------------

.. toctree::
   :maxdepth: 2

   quick

Installation
-------------

.. toctree::
   :maxdepth: 2

   install

Usage
-------------

.. toctree::
   :maxdepth: 2

   usage

API reference
-------------

.. toctree::
   :maxdepth: 2

   api


Indexes and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`


.. _Computerome HPC: https://computerome.dtu.dk
.. _Environment Modules: http://modules.sourceforge.net
.. _moab/torque: http://www.adaptivecomputing.com
