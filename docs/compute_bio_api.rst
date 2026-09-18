.. _compute_bio_api:

compute.bio Worker Protocol
============================

This is the wire contract bio-pype's client
(:mod:`pype.utils.compute_bio_api`, :mod:`pype.utils.queue_commands`) speaks
to a compute.bio-compatible server: how a worker registers, reports
progress, and polls for commands like ``cancel`` or ``resubmit_job``.

Every request carries an ``Authorization`` header with the token from
``COMPUTE_BIO_TOKEN``, but what that token means and how it is checked is up
to the server.

:download:`Download the OpenAPI spec (JSON) <_static/compute_bio_worker_protocol.json>`

.. raw:: html

   <iframe src="compute_bio_worker_protocol.html" style="width:100%; height:85vh; border:none;"></iframe>
