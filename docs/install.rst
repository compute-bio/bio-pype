Get started
.. index:: Get started

Get started
===========

Requirements
____________

*Bio-pype* is a python package available from the `python package index`_,
therefore in order to install and run it, it is required a recent version
of python (Python >= 3.4).


.. note::
   Earlier version of *bio-pype* supported `python2.7`, however after official
   `sunsetting of python2.7 in 2020`_ and the increasing divergence of `python3`,
   `bio-pype` will be only support python3 from version `2.0.0`


Installation
____________

.. note::
   It is strongly advised to use `virtualenv`_ to install the module locally.

From pip:
--------

.. note::
    The installation from pip may not include the latest fixes/features but it
    is generally a good choice for a production environment.
    
.. code-block:: bash

   pip install bio_pype

From git:
---------

.. code-block:: bash

   git clone https://bitbucket.org/ffavero/bio_pype
   cd bio_pype
   python -m unittest discover
   python setup.py install

.. _virtualenv: https://virtualenv.pypa.io
.. _python package index: https://pypi.org
.. _sunsetting of python2 in 2020: https://www.python.org/doc/sunset-python-2/