.. index:: Carbon tracking, Energy, CO2eq, PYPE_CARBON_COUNTRY, PYPE_CO2EQ_SRC

.. _carbon_tracking:

Energy and Carbon Tracking
==========================

Bio-Pype can estimate the **energy consumption** (kWh) and **CO2eq footprint**
(grams) of every snippet it runs and roll those numbers up to a pipeline-level
summary.  The feature reuses the per-second telemetry already collected by the
:ref:`resource monitor <logs>` (CPU utilisation, memory, GPU power) and
combines it with a power model and an electricity *carbon intensity* value
(gCO2eq/kWh).

It is **off by default** and adds **no external dependencies** (standard library
only: ``urllib``, ``json``, ``xml.etree``).  When disabled, pipelines run
exactly as before.


What you get
------------

Once enabled, three artifacts are produced automatically:

**Per-job estimate**: written under the ``co2`` key of each job's
``resource_consumption`` in the pipeline runtime, and logged at job completion::

    INFO: CO2 estimate: 12.3400 gCO2eq (45.6000 Wh), intensity 280 gCO2eq/kWh [DK]

**Pipeline summary**: rolled up across all jobs into
``__pipeline_metadata__.carbon`` and printed at the end of the run::

    Carbon & efficiency
      Energy:       0.4560 kWh
      CO2eq:        127.68 g
      SCI:          4.21 gCO2/GB  (30.32 GB processed)

The *SCI* line (Software Carbon Intensity) is shown only when input/output data
sizes were recorded; it expresses grams of CO2eq per GB of data processed.
A snippet's input is what it is handed through its arguments, sized when each
input is declared and before its command runs. Files it passes between its own
commands are not counted. Profile files (reference genome, indexes, caches) are
recorded apart as ``reference_size_bytes`` in ``data_sizes.json`` and are not
part of the SCI.

**Power profile**: a time-binned curve of total instantaneous pipeline power is
written to ``pipeline_power_profile.yaml`` in the pipeline log directory.  Each
bin (30 minutes wide by default) records mean power and energy::

    - t: '2026-06-14T10:15:00'
      power_w: 412.5
      energy_wh: 206.25
    - t: '2026-06-14T10:45:00'
      power_w: 388.1
      energy_wh: 194.05

Concurrent jobs are summed, so the curve reflects the whole workflow's draw over
wall-clock time, not any single job.


Enabling carbon tracking
-------------------------

Two variables switch the feature on:

* ``PYPE_CARBON_COUNTRY``: the electricity region/zone to price emissions
  against (e.g. ``DK``, ``DE``, ``FR``).  **Setting this is what activates
  tracking**: without a region, the resource monitor never creates a carbon
  cache and no estimates are produced.
* ``PYPE_CO2EQ_SRC``: which provider supplies the carbon intensity value.

Add them to ``~/.bio_pype/config`` or export them::

    PYPE_CARBON_COUNTRY=DK
    PYPE_CO2EQ_SRC=entsoe
    ENTSOE_API_KEY=your-entsoe-token

If ``PYPE_CO2EQ_SRC`` is left unset but ``PYPE_CARBON_COUNTRY`` is set, the
provider is **auto-routed from the zone** (EU bidding zones → ``entsoe``,
``GB``/DNO regions → ``uk``, ``AU-*`` → ``au``, anything else →
``electricitymaps``).  When the routed provider has no usable credential the
fetch simply fails and tracking falls back to the static intensity
(``PYPE_CARBON_FALLBACK_G_PER_KWH``, default 300 gCO2eq/kWh) so you still get
energy numbers.


Carbon intensity providers
--------------------------

Intensity fetching is delegated to the ``bio-pype-carbon-intensity`` package
(import name ``carbon_intensity``), using its single-zone worker fast path.
A single provider is queried per run, selected by ``PYPE_CO2EQ_SRC``:

.. list-table::
   :header-rows: 1
   :widths: 22 18 60

   * - ``PYPE_CO2EQ_SRC``
     - Credential
     - Source
   * - ``entsoe``
     - ``ENTSOE_API_KEY``
     - ENTSO-E generation mix.  EU coverage; includes a 24-hour forecast used
       for green-window scheduling.  The worker fast path is the quick
       production-only estimate (no import/export flow tracing); consumption
       intensity is served by the ``compute_bio`` provider instead.
   * - ``uk``
     - *(none needed)*
     - carbonintensity.org.uk, covering ``GB`` national plus DNO regions such as
       ``GB-LONDON``.  Precomputed by NG ESO, 48-hour forecast.
   * - ``au``
     - ``OPENELECTRICITY_API_KEY``
     - OpenElectricity + AEMO NEMWEB for the Australian zones ``AU-NSW1`` …
       ``AU-WEM``, with a ~40-hour forecast on the NEM.
   * - ``electricitymaps``
     - ``ELECTRICITY_MAPS_API_KEY``
     - Electricity Maps direct CO2eq signal.  Global coverage, higher precision.
   * - ``compute_bio``
     - ``COMPUTE_BIO_TOKEN`` / ``COMPUTE_BIO_API_URL``
     - compute.bio API proxy (see :ref:`configuration`).

There is **no fallback chain between providers**: if the configured provider
fails, the cache falls back to a recent past hour's value for the same zone
(labelled ``stale``) and, failing that, to
``PYPE_CARBON_FALLBACK_G_PER_KWH`` (labelled ``fallback``).

Providers also state whether their figure is **production** or **consumption**
based — whether imported electricity is accounted for.  The two are different
answers for the same zone and hour and must not be compared: the ENTSO-E
worker fast path is production-only, while ``compute_bio``, ``uk`` and
``electricitymaps`` serve consumption figures.  The value is recorded in each
job's ``co2.accounting``.


Intensity caching
-----------------

Carbon intensity is fetched at most **once per hour per region**, regardless of
how many jobs or concurrent workers are running.  Values are stored as one
small JSON file per region per hour under ``~/.bio_pype/carbon_cache/`` (path
fixed as ``PYPE_HOME/carbon_cache``), written atomically with ``os.replace``.

Files rather than a database, for two reasons.  SQLite's write-ahead log does
not work on NFS, which is where pype normally runs; and a schema change to a
database created with ``CREATE TABLE IF NOT EXISTS`` and no version left the
old table in place, so every read and write failed and every run silently
reported the flat default until the file was deleted by hand.  There is no
schema here to outlive its code, and an unreadable file is simply replaced by
the next value.

Quality labels
^^^^^^^^^^^^^^

Every cached value carries a label saying what it is, and the label travels
with it into each telemetry sample and on into the run summary:

.. list-table::
   :header-rows: 1
   :widths: 18 82

   * - Label
     - Meaning
   * - ``actual``
     - A published measurement of that hour.
   * - ``estimated``
     - Modelled for an hour whose actual is not published yet.  This is the
       **best obtainable value for the hour you are in** for ENTSO-E and
       compute.bio alike, not a degraded one.
   * - ``forecast``
     - Day-ahead prediction.
   * - ``stale``
     - A real value, but for an earlier hour; used when the current hour has
       nothing at all, up to three hours back (a day, for a cloud instance
       that cannot fetch for itself).
   * - ``degraded``
     - compute.bio's flow-tracing solve did not converge for that hour.
   * - ``unknown``
     - A value from before labels existed (an older cache file or an older
       telemetry sample).
   * - ``fallback``
     - ``PYPE_CARBON_FALLBACK_G_PER_KWH``; not a measurement of anything.

A weak value never owns the hour.  A write replaces what is stored when its
label is better, so the day-ahead forecast that is often all that is available
at ``:00`` is corrected as soon as a real value appears.  It also replaces it
when the label is *equal* and the number has moved, which matters more than it
sounds: a forecast issued two days ahead and one issued twenty minutes ago
carry the same label, so without this the older one would own the hour until
an ``estimated`` arrived, and on a provider that publishes late that is not
guaranteed to happen at all.  A write is always the newest thing in play, and
for a fixed target hour a later issue means a shorter lead time.

Re-writing the same number changes nothing and is skipped, so a file's
modification time moves only when the value really moved.  Each file also
records which process wrote it (``written_by``, ``written_host``,
``written_pid``); that is purely diagnostic, but with one file per hour it is
the quickest way to see whether a coordinator, a worker that took over, or a
seeded cloud instance produced the value a run was charged at.

When the API is asked
^^^^^^^^^^^^^^^^^^^^^

Attempts happen at ``:00``, ``:20`` and ``:40``, not once at the hour
boundary, because compute.bio computes the fresh value at ``:05`` and the
solve takes time.  A checkpoint costs nothing when the stored label already
meets the target: on a healthy zone the first refresh returns ``estimated``
and nothing further happens all hour.

The **coordinator refreshes first** and workers wait out a grace period plus a
random stagger of up to a minute.  Neither checks the other: a live
coordinator simply gets there first, and if it dies mid-hour the grace expires
and the first worker to take the lock takes over.  A bare ``pype snippets``
run with no pipeline behaves identically, one minute later.

The role changes **only** when a process first attempts; every process reads
and writes the same files with the same code.  This matters because the run
lock is per run, so two pipelines started by one user are two coordinators
with the same zero offset, arriving at every checkpoint in the same instant.
One of them loses the race every time, and losing costs nothing: a process
denied the lock re-reads the cache before falling back, so it picks up what
the winner just wrote instead of serving a stale value until the next
checkpoint.

The fetch lock is **load shedding, not mutual exclusion** — it cannot be
relied on over NFS.  Reads take no lock at all: a write finishes with
``os.replace`` onto a temporary file in the same directory, and that rename is
atomic server side, so a reader sees either the old file or the new one and
never a partial write.  A lock failure therefore costs a couple of extra API
calls in an hour rather than a wrong value for the whole hour.

If the cache directory is unusable the run says so in its log, once, and each
process falls back to one API call per hour of its own.  That is a real
degradation, not a silent one.

Cloud queues: seeded, never fetching
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The picture above assumes every process sees one cache directory, which holds
on a cluster with a shared home but not on a cloud queue, where each job gets
its own instance with its own disk.  A fetch lock there is uncontended, so it
would shed nothing and every instance in a run would call the API for itself,
from a different address each time.

So a cloud instance runs as a **follower** (``PYPE_CARBON_ROLE=follower``, set
by the queue on the instance it creates, never by hand).  A follower never
calls the API under any circumstance.  Its cache is seeded by the coordinator,
which rsyncs ``PYPE_HOME`` when the instance is created and pushes the carbon
cache again whenever its own value changes, which is at most three times an
hour.  Because a follower cannot improve on what it has, it will reuse a value
up to a day old rather than dropping to the flat default, and reports it as
``stale`` so the run summary says plainly what happened.


The power model
---------------

Power for each telemetry interval is estimated as the sum of CPU, GPU and memory
contributions:

* **CPU**: from the per-core idle and loaded watts, the cores the job asked
  for and the cores it actually used.  See `Calibrating node power`_.
* **GPU**: measured watts from NVML when available, else 0 W.
* **Memory**: estimated at ~0.375 W per GB of resident memory.

Energy is power integrated over the interval; CO2eq is energy times the carbon
intensity for that interval.  Two accounting methods are recorded in the
estimate's ``method`` field:

* ``timeline``: each per-second sample is priced with the carbon intensity in
  effect at that moment (most accurate).
* ``summary``: a single average applied to the job summary (used as a fallback
  when per-sample data is insufficient).

Intervals whose intensity is unknown still contribute **energy**; they are
simply not attributed any CO2.  Alongside the totals each job records
``intensity_coverage``, seconds of run time per quality label, which the
pipeline summary rolls up and the console reports::

    CO2eq:        2.10 g  (68% measured, 32% forecast)

A run that was mostly not measured says so explicitly rather than presenting a
number as if it had been observed.


Calibrating node power
^^^^^^^^^^^^^^^^^^^^^^^

The defaults describe a generic data-centre CPU core and err on the high side.
Measuring them on your own hardware is what makes the estimate specific:

.. list-table::
   :header-rows: 1
   :widths: 32 68

   * - Variable
     - Description
   * - ``PYPE_POWER_IDLE_W``
     - Power draw of **one logical CPU** on an idle machine (W).
       Default 2.0.
   * - ``PYPE_POWER_LOADED_W``
     - Power draw of **one logical CPU** at full load (W). Default 6.0.

Both are **per logical CPU**, not per node. A whole-node figure divided by the
node's logical CPU count is the value to use, and the benchmark below does that
division for you.

Measuring them
""""""""""""""

Run the bundled benchmark snippet on the machine you want to characterise. It
records idle then loaded power, using Intel RAPL where the kernel exposes it
and falling back to a TDP estimate otherwise::

    pype snippets _benchmark_power --output power.json

.. important::

   **Run it on an idle machine.** The idle phase measures whatever the machine
   draws at that moment, so anything else running is folded into the idle
   figure, which narrows the idle-to-loaded range that every later estimate
   interpolates across. The snippet requests an exclusive allocation, which
   covers a scheduler, and warns when the load average shows the machine is
   busy, which covers a workstation.

The snippet logs the two settings ready to copy::

    Benchmark complete: method=rapl, 96 logical CPUs,
      whole package idle=100.0W loaded=450.0W
    Set: PYPE_POWER_IDLE_W=1.042 PYPE_POWER_LOADED_W=4.688

``power.json`` keeps both forms: ``power_idle_w`` and ``power_loaded_w`` are the
whole-package measurement, ``power_idle_w_per_core`` and
``power_loaded_w_per_core`` are what the settings take, and ``cpu_count`` and
``cpu_model`` record what they were measured on.

If RAPL is not readable the ``method`` field reads ``tdp_estimate`` and the
values are derived from the CPU's rated TDP rather than measured. That is still
usable, but say so if you report the figures. ``energy_uj`` is root-readable
only on current kernels, so a measured result generally needs either a
workstation you administer or a cooperative cluster.

.. note::

   **On a cloud instance the benchmark can only estimate.** Hypervisors do not
   expose the RAPL registers to a guest, so ``/sys/class/powercap`` is absent
   and the result is always ``tdp_estimate``, from a CPU model string the
   hypervisor may itself have masked. Where a vCPU is a hyperthread of a host
   core, which is the usual arrangement for shared instance types, the per-core
   figure is roughly half that of a dedicated core. If your provider publishes
   a per-instance footprint, deriving the watts from that is better than
   benchmarking inside the guest.

How a job's power is derived
""""""""""""""""""""""""""""

CPU power for a job has two terms::

    idle_per_core   * cores_held
    + (loaded_per_core - idle_per_core) * cores_busy

``cores_busy`` is the measured CPU time per wall-clock second, following the
convention where one fully busy core is 100%. It is not capped: a step that
requests 4 CPUs and runs 20 threads is charged for 20 cores of work, because
that energy was spent.

``cores_held`` is the larger of the step's requested ``ncpu`` and
``cores_busy``. Holding a reservation costs something even when nothing runs on
it, so a step waiting on I/O for hours is not free, and a step that exceeds its
request carries the static draw of what it actually occupied.

When a step declares no ``ncpu``, the two terms collapse and the estimate is
simply ``loaded_per_core * cores_busy``.

Measured GPU wattage and an estimate for memory are added on top, unchanged by
any of the above.

The values are global to a run and are applied to every node it touches. Per
logical CPU, draw varies far less between machine generations than whole-node
draw does, so a single representative pair is a reasonable approximation across
a heterogeneous cluster. Where the difference matters, run the benchmark on the
node type you care about and set the values per run.


Green-window scheduling
-----------------------

When the configured provider publishes a forecast (``entsoe``, ``uk``, ``au``,
``electricitymaps``), Bio-Pype also caches the upcoming carbon intensity slots.
This enables finding the lowest-carbon contiguous window in which to run a
deferrable workload of a given duration before a deadline, which is the basis
for scheduling jobs when the grid is cleanest.  This is consumed
programmatically (``carbon.find_green_window`` over the slots returned by
``carbon.fetch_intensity``) and is still being surfaced in the CLI.

Forecast slots are stored at forecast quality, so a slot cached ahead of time
is replaced by the real value once the hour arrives.


Configuration reference
-----------------------

All carbon-related variables, for quick reference:

.. list-table::
   :header-rows: 1
   :widths: 34 16 50

   * - Variable
     - Default
     - Description
   * - ``PYPE_CARBON_COUNTRY``
     - *(unset)*
     - Electricity region/zone; setting it enables tracking.
   * - ``PYPE_CO2EQ_SRC``
     - *(unset)*
     - Provider: ``entsoe``, ``uk``, ``au``, ``electricitymaps`` or
       ``compute_bio``; unset auto-routes by zone.
   * - ``ENTSOE_API_KEY``
     - *(unset)*
     - Token for the ``entsoe`` provider.
   * - ``OPENELECTRICITY_API_KEY``
     - *(unset)*
     - Token for the ``au`` provider.
   * - ``ELECTRICITY_MAPS_API_KEY``
     - *(unset)*
     - Token for the ``electricitymaps`` provider.
   * - ``PYPE_CARBON_FALLBACK_G_PER_KWH``
     - ``300.0``
     - Static intensity used when nothing else is available, including a
       recent past hour.  Intervals priced with it are labelled ``fallback``
       and counted separately in ``intensity_coverage``, so a run that leans
       on it is visible rather than reporting a plausible-looking number.
   * - ``PYPE_CARBON_ROLE``
     - ``worker``
     - When this process may call the intensity API: ``coordinator`` at the
       checkpoint, ``worker`` after a grace period, ``follower`` never.  Set
       by cloud queues on the instances they create; there is no reason to set
       it by hand, and a pipeline coordinator ignores it because it declares
       its own role.
   * - ``PYPE_POWER_IDLE_W``
     - ``2.0``
     - Idle power of one logical CPU (W).
   * - ``PYPE_POWER_LOADED_W``
     - ``6.0``
     - Full-load power of one logical CPU (W).

See :ref:`configuration` for the complete list of Bio-Pype environment
variables.
