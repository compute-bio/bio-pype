.. index:: Snippets

Snippets
========

Basic Snippet Structure
-----------------------


Reference arguments results and files
-------------------------------------


Using Namespaces
----------------


Path
""""


Environment Modules
"""""""""""""""""""


Docker/Singularity/uDocker
""""""""""""""""""""""""""



Advanced Snippets in Python
--------------------------- '

The snippets are located in a python module (mind the __init__.py
in the folder containing the snippets).
In order to function, each snippet need to have 4 specific function:

    1. *requirements*: a function returning a dictionary with the
       necessary resource to run the snippet (used to allocate
       resource in queuing systems)
    2. *results*: a function accepting a dictionary with the snippet
       arguments and returning a dictionary listing all the files
       produced by the execution of the snippet
    3. *add_parser*: a function that implement the
       :py:mod:`argparse` module and defines the command line
       arguments accepted by the snippet
    4. a function named as the snippet file name (without
       the *.py* extension), containing the code for the execution of
       the tool


A very minimalistic snippets structure

.. literalinclude:: ../test/data/snippets/test.py
   :language: python

An example of snippets written in markdown:

.. literalinclude:: ../test/data/snippets/md_snippet.md
   :language: markdown
