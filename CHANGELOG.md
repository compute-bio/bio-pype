# Changelog

Anything before `2.0.99rc4` (March 2026) is not covered.
Versions rc5, rc7, rc11 and rc12 were bumped but never tagged, so their changes
are folded into the next tagged release.

Entries marked **Breaking** need action when upgrading.

## Unreleased

### Added
- Switches: one pipeline with more than one path, e.g. with or without a normal.
  `info.switches` declares a flag or a choice, and `when: {mode: tumor_only}` on
  a step or on an argument says when it is part of the run. An argument is
  required only if something that is part of the run uses it, and refused if
  nothing does, so a forgotten sample stops the command and never changes the
  analysis. `pype validate` checks every path.
- `pype run`: an entry of `template_arguments` can be the number of values of an
  `nargs` argument, `n_tumors: {count: sample_name_tumor}`. With `%(n_tumors)s`
  in the path of a multi-sample output, adding a sample gives a new folder and
  the step runs again instead of being skipped. The argument needs `nargs` `*`
  or `+`, checked when the pipeline is loaded.
- `pype validate` reports a default of `true` on a flag (`action: store_true`):
  the default of a flag is never used.
- Docs: all the keys of the `info` section, including `template_extra_paths`.

### Fixed
- `final_outputs` pruning removed jobs that were still needed, when the
  intermediate files had been deleted:
  - a job shared by the samples of a batch, if one of the samples was finished;
  - the job before a skipped step, if another step needed it too;
  - a step of a sub-pipeline with its own final output missing, if a later
    final output was present.

### Changed
- **Breaking**: a step key that does not exist (`final_output` for
  `final_outputs`) is an error when the pipeline is loaded, with the closest
  valid key. Before it was ignored.
- **Breaking**: `final_outputs` on a `pipeline` or `batch_pipeline` step is an
  error. It did nothing there: declare it on the steps of that pipeline.

### Removed
- The stall metric of the snippets, which found almost nothing and did not look
  at the I/O.
- The `semantic-version` dependency, never used, and functions without callers.

## 2.0.99rc15

### Added
- Registry: `metadata.yaml` at the module root can set `homepage` and `icon`,
  published with the rest of the workflow metadata.
- Docs: a cheatsheet page in the developer guide.

### Fixed
- `resource_matcher` abide the requested resources if any of the partitions can
  allocate the amount requested; Before this fix the requests were cut to match
  the partition with higher score, factoring the fair-share (slurm) as a preferred
  criteria. Jobs requesting 2 days of walltime were allocated to a 1 day max queue.
- `dry_run` queue records batch steps like the real queues do (one `batch_id`
  per batch step), so dry runs of batch pipelines show the right DAG.
- `pype run` casts pipeline arguments to their declared type instead of passing
  every value as a string; int choices now match.
- An optional `_input_`/`_output_` argument whose default is an empty string no
  longer binds an empty path, same as `None`. The validator warns about it.
- Registry: file URLs come from a table of known git hosts (GitHub, GitLab,
  Bitbucket, Codeberg) instead of guessing from the remote; an unknown host
  warns at build time. Downloads time out after 30 s instead of hanging.

### Changed
- `nargs arguments` with defaults in pipelines are expanded to match the size of
  other nargs arguments, to zip the arg with each element of a batch. This also
  allows to set only 1 argument when it's the same for all the batch:
  `pype pipelines my_wf --batch_list_arg_0 1 2 --batch_list_arg_1 A B --batch_list_arg_2 C`
  will results in the argument sets `[1, A, C] [2, B, C]` (behaving like a non
  batch argument).
- `singularity` containers are now executed with the `--cleanenv`. Profiles that include
  this option as `extra_args` need to be updated.

## 2.0.99rc14 (2026-12-03)

### Added
- `scaleway` queue: instances are reused within the 60 minute minimum billing
  period. Instead of being terminated as soon as a job completes, the instance
  is kept idle and given to the next job that fits it.
- `SCW_INSTANCE_REUSE_TTL_S` (default 3600) sets the reuse window; `0` turns
  reuse off.
- `SCW_REUSE_AFTER_FAILURE` (default off): also reuse the instance of a job
  whose command exited nonzero.
- `scratch_gb` snippet requirement: the `scaleway` queue sizes the scratch
  volume from it instead of the global default, so a fan-out of small jobs does
  not mount a large scratch volume each.
- `SCW_QUOTA_WAIT_S` (default 1800): a volume create refused for quota is
  retried for this long instead of failing the job.
- `scaleway` queue: a job stays pending until its volumes fit the project's
  block storage quota, instead of failing on a worker that is already billing.
- `scaleway` queue: batch iterations run on lanes. An instance that finished an
  iteration is reused by the same batch with its restored inputs still
  attached, and a finished batch's snapshots are merged into one.
  `compact --single` does the same for a profile.
- API: `resubmit_all_failed` resubmits every failed or cancelled job of the run,
  and a job can be resubmitted while its parents are still running.
- `reference_size_bytes` in `data_sizes.json`: profile files a snippet reads,
  recorded apart from its input.

### Changed
- **Breaking**: `pype pipelines` without `--queue` now uses `dry_run` (unless
  the queue package names a default), so a forgotten flag never submits work.
- Input size is what a snippet is handed through its arguments, measured before
  it runs. Files passed between its own commands are not counted, and profile
  files are reported as reference and left out of the SCI. Sizes and SCI are
  not comparable with logs of earlier versions.
- `clean_after` also runs for steps that completed while no coordinator was
  running (walltime, then `pype resume`), on every queue.
- Step `requirements` in a pipeline override the snippet's key by key instead of
  replacing them all.
- `scaleway` queue: the shared volume pool is removed; a volume no longer
  outlives the job that created it.
- `scaleway` queue: every job now gets `ncpu` raised to the cores of the
  instance it runs on and `mem` raised to its RAM.
- `scaleway` queue: the worker type is chosen by architecture, unavailable
  instance types are skipped, and a job waits for a compatible instance instead
  of failing. Block storage uses the SBS API, including dev instances.
- `scaleway` queue: the tmp folder is bind mounted too, volume ordering in the
  overlay is fixed, and harvest matches wildcard output paths held in
  snapshots.
- Snippets handle SIGTERM (queue cancel, walltime, memory kill): the child
  processes and containers are stopped, and the per-stage container working
  directories are removed. Docker containers run with `--init`.
- Pipelines depends_on now accept any level of nested subpipelines, for instance
  to pick up a specific substep we can use: `step_align.step_qc.step_mosdepth`

### Fixed
- Batch file argument definitions don't break nargs arguments anymore. 
- Overlay harvest failed (rsync "Permission denied") on a scratch file its
  owner could not read, e.g. one moved from an ACL-managed filesystem with mode
  0000; the output was then lost with the scratch cleanup. Harvest now adds
  owner read to files (other bits kept) and owner rwx to folders, so harvested
  outputs can still be removed.
- Spelling and outdated information in the docs.
- Input size of a step reading files from a folder it also writes to was
  counted as near zero.
- Resource monitor reported impossibly high usage at the end of a process.
- `pype run` dropped int, float and bool arguments, and arguments used only in
  `clean_after` were not exposed on the command line.
- Boolean arguments in pipeline and profile spec steps (`--flag: true`) were
  passed to the snippet as the text `True`; they now become the bare flag
  (`false` drops it).
- `pype profiles build`: a variable that references itself
  (`key: '%(key)s'`) is exposed as a `--key` option instead of being treated as
  already defined.
- `scaleway` queue: fewer attached volumes during profile builds, cleanup of
  volumes when a profile build is resumed, and fixes to `prepare_input` and
  overlay harvest.
- Registry: a workflow can ship queue modules (fetched and hash-checked on
  install, with a warning since they run on the coordinator). Hidden snippets
  and pipelines (leading `_`) are published as well.

## 2.0.99rc13 (2026-10-24)

### Added
- `clean_after` on `snippet` steps: a list of consumed intermediates that the
  coordinator removes through the storage backend once the step completes
  (initial version, not valid on batch steps).
- Registry: pipeline reloading, so validation and the registry see edited
  pipelines.
- Profile specs accept composite arguments and the other shorthand conventions.

### Changed
- A deduplicated snippet now merges the dependencies of all its callers, so a
  shared job waits for every branch that uses it. Safe, but it creates a join
  point between parallel branches; lift the shared step above them if that
  matters.
- Container path replacement also covers quoted or tagged arguments and
  patterns such as `--arg=/value/to/replace/in.out`.

### Fixed
- Cancelled jobs are now really removed from the runtime yaml when pruning
  upstream of finished `final_outputs`.
- Overlay volume mismatch when two registered outputs share a parent folder;
  volume replacement also works when the added input is a prefix rather than an
  existing file.
- Dotted dependencies on nested pipelines in validation.

## 2.0.99rc12 (2026-09-10, untagged)

### Added
- Scaleway: scratch volumes are reused through one shared pool, to avoid paying
  the 60 minute minimum billing period repeatedly. The volume registry is
  copied to workers.
- First documentation of the external compute.bio API.
- Matrix room link in the docs.

### Changed
- Scaleway default maximum concurrent instances lowered to 8.
- Python minimum version updated; install instructions use `--pre` from PyPI.

### Fixed
- An empty string default was over quoted and evaluated as set.
- Missing maximum job count in the queue config.

## 2.0.99rc11 (2026-08-21, untagged)

### Added
- **PBS and PBS Pro queues**, as two separate modules (`pbs`, `pbs_pro`).
- Scaleway queue (still tentative), with its own documentation:
  - copy on write storage backend, profile building under it
  - snapshot registry compaction, with the registry saved into a snapshot
    together with `PYPE_MODULES`, so restoring a coordinator restores the
    workflow too
  - runtime compaction of small snapshots, bounded by the instance attach limit
  - `harvest-results` to upload final outputs to object storage, with a
    verified `--purge`
  - retries, timeouts and ssh multiplexing for API and ssh calls
  - jobs fail if their logs or snapshots cannot be retrieved
  - the job cap is now enforced (it was counted but never checked)
  - instances come with `pype`, CUDA and the needed environment preset
- Coordinator identity (host, pid, scheduler or instance id) recorded in
  `__pipeline_metadata__`.
- CPU model, partition, queue and instance type recorded per job in the runtime
  yaml.
- Previous attempts keep their `stdout` and `stderr` (`stderr.<n>`);
  `get_snippet_logs` accepts an `attempt`.
- Registry CLI split into user and developer sub commands, `.yaml.spec` support.
- Profile spec documentation.
- Pipeline arguments are validated, the validator uses the introspect module,
  and `%%` escaping in SnippetMd is checked.
- Python tracebacks are hidden by default for readable errors.

### Changed
- **Breaking**: the default profile concept is removed. `pype pipelines` and
  `pype run` need an explicit profile. Snippets may still run without one, with
  a warning.
- **Breaking**: the energy estimate no longer uses TDP. It uses loaded and idle
  power per core (`PYPE_POWER_LOADED_W`, `PYPE_POWER_IDLE_W`). The defaults are
  deliberately high, so uncalibrated numbers read inflated. SCI values are not
  comparable with earlier runs.
- **Breaking**: carbon intensity cache is now a directory of JSON files instead
  of SQLite. Results carry a quality label (measured, estimated, forecast,
  stale), and the coordinator fetches with workers stepping in only after a
  grace period. Cloud instances run as followers of the coordinator's cache.
- The pipeline coordinator is monitored too, and its consumption is added to
  the carbon total.
- `pype resume` takes the coordinator lock first; a repeated resume of a live
  run is a no op. Cancelling in flight work needs `--cancel-running`, and
  `--sync` is a deprecated no op.
- The final progress push to compute.bio happens after finalisation again, so
  the carbon block and coordinator summary reach the server.
- Chunk commands resolve inputs and outputs when they run, so globs see files
  produced by earlier steps.
- Whole code base reformatted with black, and type imports made Python 3.12
  compatible.
- Numeric settings (`PYPE_MAX_JOBS_IN_QUEUE`, `PYPE_NCPU`, `PYPE_GPU`,
  `PYPE_NPU`) are typed as integers in `__config__`.
- Duplicated helpers consolidated across queue modules, with a shared job count
  quota manager.
- LSP updated to pygls 2.

### Fixed
- Resume no longer treats running jobs as lost when `max_jobs` was saved as
  `null`, which previously led to duplicate submissions.
- A run that died mid loop no longer reports "All jobs completed successfully".
- A snippet declaring the same path as input and output; an input that is a
  child of an output path.
- Folder size estimates with many small files, and leftover mounted volumes
  after a failed attempt.
- `results.tsv` written with `\n` line endings.

## 2.0.99rc10 (2026-07-27)

### Added
- **LSF queue** (initial implementation), with exclusive GPU allocation.
- Node pruning on SLURM and LSF, to keep only the nodes with the wanted GPUs.
- `batch_align` on batch steps: each iteration depends only on the matching
  iteration of the batch step it follows, by position or by shared key.
- `columns` on `batch_file_arg`: filter or rename batch file columns per step.
- `depends_on` with dotted references to steps inside sub pipelines.
- `pype run` template expansion, enabling batch pipelines, and a new
  `pype.utils.templates` module.
- `PYPE_TMP` and `TMPDIR` rework, with an argument syntax for it in SnippetMd.
- GPU label in resource stats.
- Carbon intensity now comes from the `carbon-intensity` package.

### Changed
- **Breaking**: `argparse` is no longer a dependency, and the minimum Python
  version is 3.12.
- Final outputs pruning uses qualified step paths (`step_sub.step_align`), also
  reported in `pipeline_outputs.tsv`.
- Partitions with better fitting resources score higher; total memory is
  requested instead of memory per slot.
- Input size calculation reworked.
- Documentation rewritten and wrapped at 80 characters.

### Fixed
- Choices cast to their declared type in SnippetMd and pipelines.
- `pype run` with non string arguments.
- Various expansions (`TMPDIR`, chunk paths, input and output paths).
- Errors on log files that do not exist yet.
- Config generator and conda build timeout.

## 2.0.99rc9 (2026-06-29)

### Added
- Storage backends for every mode (direct, overlay, cloud), with documentation.
- Instance type selected from snippet requirements; PYPE variables and live
  resources passed explicitly to the command.
- `pype.utils.logs`: the formal definition of the log folder hierarchy.
- Power profile curve estimated at the end of a pipeline, in 30 minute bins.
- Folder paths allowed in result validation.

### Changed
- The runtime yaml is held in memory by `Runtime` and flushed once per poll
  cycle, instead of read and written per operation.
- Resume reads timestamps from logs, does not reset completed jobs, and shuts
  down gracefully.
- Previous attempts archive an average of samples, not the full timeline.
- Resubmitting with edited resources rewrites the requirement variable in the
  stored command.
- Exceptions are no longer silenced where avoidable.

### Fixed
- Bind mount path substitution in a single regex pass; paths with variables
  are expanded before the overlay is created.
- Scratch volumes are always cleaned up, also on error or interrupt.

## 2.0.99rc8 (2026-05-20)

### Added
- **Profile builder** (`pype profiles build`) and profile usage audit.
- **`final_outputs`** on pipeline steps and a `pipeline_outputs.tsv` manifest;
  DAG branches with present final results are pruned.
- Deduplication of identical snippets by expected output hash.
- Edit resources and resubmit step commands for the API.
- Overlay scratch storage (`PYPE_OVERLAY_MODE`), with harvest of outputs to the
  target folders and protection against data loss.
- Generic download snippet; hidden boilerplate snippets.
- Template based paths in the profile builder, as in `pype run`.

### Changed
- **Breaking** for custom queues: `submit` is now `register` and `post_run` is
  now `execute`.
- **Breaking**: `PYPE_SLURM_ACCOUNT` and `PYPE_SLURM_PARTITION` are renamed
  `PYPE_QUEUE_ACCOUNT` and `PYPE_QUEUE_PARTITION`. When set, automatic
  selection is skipped; otherwise fair share and resource fit decide, and the
  partition config is written to the log.
- Queue internals rebuilt around `Runtime` (single writer), `Scheduler` (DAG
  readiness) and futures based `parallel` queue; the old `TaskScheduler` is
  removed.
- Cancelled jobs cascade to dependents; job status is fetched in bulk on SLURM.
- A skipped step propagates its parent dependencies.
- Scripts are run through their program, so non executable files work on
  NFS4 Isilon.

### Fixed
- NFS4 lock files (opened `a+`) and slow NFS locking.
- Fallback for read names not following the Illumina format.

## 2.0.99rc6 (2026-04-15)

### Added
- **Carbon tracking**: CO2eq per job and per pipeline, with ENTSO-E and
  Electricity Maps providers.
- Live resource timeline, I/O read and write sampling, and pipeline wide CPU
  timeline binning.
- GPU and NPU support in the `parallel` queue.
- Fair share scoring to select a SLURM partition and account.
- `exclusive` type requirement.
- `template_extra_path` in pipeline yaml.
- Tracking of previous attempts on job reset.
- `profile_name` tag on SnippetMd; profile files and variables are available
  as `%(profile_<key>)s`. Reserved key and key collision checks in profiles.
- Warning when a `~` wildcard input overlaps an output folder.

### Changed
- Queue lifecycle and monitor design consolidated in `BaseQueue`.
- Entrypoints of docker containers are ignored by default.
- List arguments expand selectively; arguments are collected recursively
  inside composite and batch arguments.
- Search shows several results when workflows share a name.

### Fixed
- `parallel` queue limits parallelism to available resources, with a race on
  job status removed.
- Jobs not submitted after dependencies were fulfilled.
- Config file settings being ignored in some cases; queue variables reload when
  queue modules reset.
- Pipelines with integer arguments used as steps of other pipelines.
- The given module path is honoured when loading environment modules.
- `nargs` argument lists.
