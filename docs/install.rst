.. index:: Installation

Installation from pip:
----------------------------------

.. note::
    The installation from pip may not include the latest fixes/features but it is generally a good choice for a production environment.
    
.. code-block:: bash

   pip install bio_pype

Installation from git:
----------------------------------

.. note::
   It is strongly advised to use `virtualenv`_ to install the module locally.

.. code-block:: bash

   git clone https://bitbucket.org/ffavero/bio_pype
   cd bio_pype
   python -m unittest discover
   python setup.py install

Using virtualenv:
----------------------------

This code guide thought the installation and use of virtualenv when the main
python installation does not include the virtualenv module.

.. code-block:: bash

   # Create a virtual environment

   python3 -m venv ~/venv_bio_pype
   
   # Activate the environment
   source ~/venv_bio_pype/bin/activate

   # Install bio_pype as instructed above from git

   # The pype command line utility will be available upon the "activation"
   # of the environment or by specifying the full path, in this case:

   # ~/venv_bio_pype/bin/pype

   # To deactivate the virtual env:
   deactivate


.. _virtualenv: https://virtualenv.pypa.io
