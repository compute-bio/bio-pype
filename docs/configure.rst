.. index:: Configuration

.. _configuration:

Configuration
=============

Local configuration file
________________________


When a configuration file in
`~/.bio_pype/config` exists, the program will read
the configuration to set the variables.


The configuration file looks like this:

.. code-block:: bash

   PYPE_TMP=/tmp
   PYPE_LOGDIR=/tmp/logs



Environment variable
____________________


Variables can also be set as environment variables.
Setting a variable in the environment will override the corresponding
variable if also set in the configuration file.


Available variables
___________________

.. .. table:: env_variables
..   :widths: 10 30

..   +------------------------+------------------------------------------------------+
..   | Variable               | Description                                          |
..   +========================+======================================================+
..   |                        | Sets the binary to launch docker or other            |
..   | PYPE_DOCKER            | container-based solution. The default value          |
..   |                        | is `docker`. I also accepts full path of the binary. |
..   |                        | It support also `udocker` and `singularity`          |
..   +------------------------+------------------------------------------------------+
..   |                        | Sets the path for the singularity sif                |
..   | PYPE_SINGULARITY_CACHE | images. There is no default path for this            |
..   |                        | variable                                             |
..   +------------------------+------------------------------------------------------+


.. list-table:: variables
   :widths: 33 66
   :header-rows: 1

   * - Variable
     - Description
   * - PYPE_MODULES
     - Sets the path of pipelines, profiles, queues and snippets at a prefix with
       the specified folder. It also overrides the path variable for each separate module.
   * - PYPE_SNIPPETS
     - Sets the path for the snippets module to the specified folder
   * - PYPE_PROFILES
     - Seta the path for the profiles module to the specified folder
   * - PYPE_PIPELINES
     - Sets the path for the pipelines module to the specified folder
   * - PYPE_QUEUES
     - Sets the path for the queues module to the specified folder
   * - PYPE_REPOS
     - Sets the path for the repos.yaml file to read
   * - PYPE_NCPU
     - It can be used to set the number of maximum CPUs to use when launching
       jobs in parallel without using an external scheduler.
   * - PYPE_MEM
     - It can be used to set the maximum amount of memory to use, when launching
       jobs in parallel without using an external scheduler
   * - PYPE_TMP
     - Sets a temporary folder that can be used in snippets using the '%(pype_tmp)s' tag
       (or by loading __config__.PYPE_CONFIG in python snippets)
   * - PYPE_LOGDIR
     - Sets the path for the log files. By default is set to`~/.bio_pype/logs`
   * - PYPE_DOCKER
     - Sets the binary to launch docker or other container-based solution. The default value is `docker`. I also accepts full path of the binary. It support also `udocker` and `singularity`
   * - PYPE_SINGULARITY_CACHE
     - Sets the path for the singularity sif images. There is no default path for this variable
