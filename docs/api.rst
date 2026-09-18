API Documentation
=================

.. currentmodule:: pype

.. autosummary::
   :toctree: _autosummary
   :recursive:
   :template: custom-module-template.rst

   pype
   pype.utils
   pype.utils.pieline
   pype.utils.snippets
   pype.utils.queues
   pype.utils.queue_base
   pype.utils.queue_commands
   pype.utils.profiles
   pype.utils.runtime
   pype.process
   pype.misc
   pype.logger
   pype.exceptions

Core Components
---------------

Pipeline Management
^^^^^^^^^^^^^^^^^^^

.. currentmodule:: pype.utils.pipeline
.. autosummary::
   :toctree: _autosummary
   :nosignatures:

   Pipeline
   PipelineItem
   get_pipelines
   get_visible_pipelines

Snippet Management
^^^^^^^^^^^^^^^^^^

.. currentmodule:: pype.utils.snippets
.. autosummary::
   :nosignatures:

   Snippet
   SnippetMd

Queue Management
^^^^^^^^^^^^^^^^

.. currentmodule:: pype.utils.queues
.. autosummary::
   :nosignatures:

   register
   yaml_dump
   SnippetRuntime
   ResourceManager
   load_queue_handler

Queue Abstraction
^^^^^^^^^^^^^^^^^

.. currentmodule:: pype.utils.queue_base
.. autosummary::
   :nosignatures:

   BaseQueue

Queue commands
^^^^^^^^^^^^^^

.. currentmodule:: pype.utils.queue_commands
.. autosummary::
   :nosignatures:

   QueueCommandHandler


Progress Tracking
^^^^^^^^^^^^^^^^^

.. currentmodule:: pype.utils.runtime
.. autosummary::
   :nosignatures:

   JobStatus
   Runtime

Profiles
^^^^^^^^

.. currentmodule:: pype.utils.profiles
.. autosummary::
   :nosignatures:

   Profile
   ProfileSpec
   pull_profile_images
   check_profile_files
   validate_program

Utilities
---------

Process Management
^^^^^^^^^^^^^^^^^^

.. currentmodule:: pype.process
.. autosummary::
   :nosignatures:

   Command
   Namespace
   DockerConfig
   Volume

Error Handling
^^^^^^^^^^^^^^

.. currentmodule:: pype.exceptions
.. autosummary::
   :nosignatures:

   PypeError
   PipelineError
   SnippetError
   ProfileError
   CommandError
