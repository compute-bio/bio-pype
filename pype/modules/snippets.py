"""Snippet command-line interface module.

This module provides the command-line interface for snippet operations:
- Individual snippet execution
- Snippet discovery and listing
- Argument parsing and validation
- Logging configuration

The module serves as the entry point for the 'pype snippets' command.

Example:
    pype snippets reverse_fa -i input.fa -o reversed.fa
    pype snippets list
    pype snippets --help
"""

import datetime as _dt
import json
import os
import signal
import sys
from pathlib import Path

from pype.__config__ import (
    PYPE_CARBON_FALLBACK_G_PER_KWH,
    PYPE_LOGDIR,
    PYPE_MONITOR_FLUSH_INTERVAL,
    PYPE_MONITOR_INTERVAL,
    PYPE_POWER_IDLE_W,
    PYPE_POWER_LOADED_W,
)
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.exceptions import CommandError, ProfileError, SnippetExecutionError
from pype.logger import PypeLogger
from pype.misc import _DummyProfile
from pype.modules.profiles import get_profiles
from pype.utils.carbon import estimate_job_co2, estimate_job_co2_from_samples
from pype.utils.logs import (
    SNIPPET_SUCCESS_MARKER,
    SNIPPET_VALIDATION_SKIPPED_MARKER,
    SnippetLogDir,
)
from pype.utils.overlay import _resolve_backend
from pype.utils.resource_monitor import ResourceMonitor
from pype.utils.snippets import get_requirements, snippets_modules_list

PYPE_SNIPPETS_MODULES = snippets_modules_list({})


def parse_args_to_dict(args_list):
    """Convert argument list to dictionary format expected by snippet results().

    Args:
        args_list: List of arguments like ['--out', '/path', '--f1', '/file', ...]

    Returns:
        Dictionary mapping argument names to values, e.g. {'--out': '/path', '--f1': '/file', ...}
    """
    arg_dict = {}
    i = 0
    while i < len(args_list):
        if args_list[i].startswith("--") or args_list[i].startswith("-"):
            key = args_list[i]
            # Check if there's a value following this argument
            if i + 1 < len(args_list) and not args_list[i + 1].startswith("-"):
                arg_dict[key] = args_list[i + 1]
                i += 2
            else:
                # Flag with no value
                arg_dict[key] = True
                i += 1
        else:
            # Skip positional arguments (shouldn't happen in current usage)
            i += 1
    return arg_dict


def _is_intermediate(path, outputs):
    """True if path is, or lives under, a declared output (i.e. produced by this run)."""
    return any(path == out or path.is_relative_to(out) for out in outputs)


def compute_input_size(manifest, log, backend=None):
    """Calculate total size of a snippet's true external inputs.

    Args:
        manifest: Dict with "inputs" and "outputs" path lists, as written to
            input_manifest.json by Command.add_input/add_output (pype/process.py).
        log: PypeLogger instance, used to warn (not silently skip) on paths
            that can't be accessed.
        backend: Storage backend, asked first for sizes it recorded when the
            data was written. Required for any backend that does not leave
            files at their real paths: this runs after the snippet, so a
            snapshot-backed input is no longer on the filesystem and a plain
            stat would contribute zero without saying so.

    Returns:
        Total size in bytes of input paths never produced by this run.
        Excludes: inputs that are themselves a declared output, inputs nested
        under a declared output directory, and (for directory inputs) any
        individual file found during the walk that is itself a declared
        output — e.g. a tool that writes its results back into the same
        directory it read its input from.
    """
    if not manifest:
        return 0
    outputs = [Path(o) for o in manifest.get("outputs", [])]
    external = [
        path
        for path in manifest.get("inputs", [])
        if not _is_intermediate(Path(path), outputs)
    ]
    recorded = backend.recorded_sizes(external) if backend else {}

    total_size = 0
    for path in external:
        if path in recorded:
            total_size += recorded[path]
            continue
        p = Path(path)
        try:
            if p.is_file():
                total_size += p.stat().st_size
            elif p.is_dir():
                total_size += sum(
                    f.stat().st_size
                    for f in p.rglob("*")
                    if f.is_file() and not _is_intermediate(f, outputs)
                )
            else:
                # Neither the backend nor the filesystem can account for this
                # path.  Counting it as zero is what made a whole run report
                # 0 GB of input and an SCI an order of magnitude too high,
                # with nothing in the log to notice.
                log.log.warning(
                    f"Input '{path}' could not be sized: it is not on this "
                    f"filesystem and the storage backend recorded no size for "
                    f"it. It contributes nothing to the data total, so SCI is "
                    f"understated."
                )
        except OSError as e:
            log.log.warning(f"Could not determine size of input '{path}': {e}")
    return total_size


def format_bytes(size_bytes):
    """Format bytes to human-readable string.

    Args:
        size_bytes: Size in bytes

    Returns:
        Human-readable string like "1.5 GB"
    """
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size_bytes < 1024.0 or unit == "TB":
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0


def write_data_sizes(log, input_size, output_size):
    """Write input/output data sizes to JSON file in log directory.

    Args:
        log: PypeLogger instance with __path__ attribute
        input_size: Total input size in bytes
        output_size: Total output size in bytes
    """
    data_sizes_file = SnippetLogDir(log.__path__).data_sizes
    data = {
        "input_size_bytes": input_size,
        "output_size_bytes": output_size,
        "input_size_human": (
            format_bytes(input_size) if input_size > 0 else "0 B"
        ),
        "output_size_human": (
            format_bytes(output_size) if output_size > 0 else "0 B"
        ),
        "ratio": round(output_size / input_size, 4) if input_size > 0 else None,
    }
    try:
        with open(data_sizes_file, "w") as f:
            json.dump(data, f, indent=2)
    except (IOError, OSError) as e:
        # Don't fail the snippet if we can't write the file
        log.log.warning(f"Failed to write data sizes: {e}")


def write_resource_stats(log, resource_stats):
    """Write resource consumption summary to JSON file in log directory.

    Args:
        log: PypeLogger instance with __path__ attribute
        resource_stats: Dict with summary statistics (avg, max, etc.)
    """
    resource_file = SnippetLogDir(log.__path__).resource_consumption
    try:
        with open(resource_file, "w") as f:
            json.dump(resource_stats, f, indent=2)
        log.log.debug(f"Wrote resource consumption to {resource_file}")
    except (IOError, OSError) as e:
        # Don't fail the snippet if we can't write the file
        log.log.warning(f"Failed to write resource consumption: {e}")


def write_co2_estimate(
    log, resource_stats, resource_samples, monitor, ncpu=None
):
    """Merge CO2eq footprint into ``resource_consumption.json``.

    Computes the estimate and writes it under a ``"co2"`` key in
    *resource_stats*, then rewrites ``resource_consumption.json``.

    Uses the timeline-matched method when *resource_samples* have embedded
    ``co2_g_per_kwh`` values (written by ``ResourceMonitor`` at collection
    time).  Falls back to the summary-based method using the static country
    default when no samples are available.

    Does nothing if carbon tracking is not configured (``monitor.carbon_cache``
    is None).  Never raises — failures are logged as warnings.
    """

    if monitor.carbon_cache is None:
        return

    region = monitor.carbon_region
    provider = monitor.carbon_provider

    # Stored per job so a runtime file can be re-read later without needing
    # the settings that were in effect when it ran.  Both always have a value.
    resource_stats["power_idle_w"] = PYPE_POWER_IDLE_W
    resource_stats["power_loaded_w"] = PYPE_POWER_LOADED_W

    try:
        if resource_samples and len(resource_samples) >= 2:
            co2 = estimate_job_co2_from_samples(
                resource_samples,
                fallback_intensity=PYPE_CARBON_FALLBACK_G_PER_KWH,
                power_idle_w=PYPE_POWER_IDLE_W,
                power_loaded_w=PYPE_POWER_LOADED_W,
                ncpu=ncpu,
            )
        else:
            co2 = {}

        if (
            not co2
            and resource_stats
            and PYPE_CARBON_FALLBACK_G_PER_KWH is not None
        ):
            co2 = estimate_job_co2(
                resource_stats,
                PYPE_CARBON_FALLBACK_G_PER_KWH,
                power_idle_w=PYPE_POWER_IDLE_W,
                power_loaded_w=PYPE_POWER_LOADED_W,
                ncpu=ncpu,
            )
            co2["method"] = "summary"

        if co2:
            co2["region"] = region
            co2["provider"] = provider or "auto"
            # Accounting comes from the record the provider returned, not from
            # its name: compute.bio serves a consumption figure and used to be
            # labelled production, while the ENTSO-E *worker* path is
            # production-only even though the backend solve is not.
            last = monitor.carbon_cache.get(
                region, _dt.datetime.now(_dt.timezone.utc)
            )
            if last is not None:
                if last.accounting:
                    co2["accounting"] = last.accounting
                if last.source:
                    co2["provider"] = last.source
            resource_stats["co2"] = co2
            resource_file = SnippetLogDir(log.__path__).resource_consumption
            with open(resource_file, "w") as f:
                json.dump(resource_stats, f, indent=2)
            coverage = co2.get("intensity_coverage") or {}
            log.log.debug(
                f"CO2 estimate: {co2.get('co2_g', 0):.4f} gCO2eq "
                f"({co2.get('energy_kwh', 0) * 1000:.4f} Wh), "
                f"intensity {co2.get('carbon_intensity_g_per_kwh') or 0:.0f} "
                f"gCO2eq/kWh [{region}]"
                + (
                    f", coverage {'/'.join(sorted(coverage))}"
                    if coverage
                    else ""
                )
            )
    except Exception as e:
        log.log.warning(f"Failed to write CO2 estimate: {e}")


def write_resource_samples(log, samples):
    """Write full time-series resource samples to JSON file.

    Args:
        log: PypeLogger instance with __path__ attribute
        samples: List of sample dicts with timestamp and metrics
    """
    samples_file = SnippetLogDir(log.__path__).resource_samples
    try:
        with open(samples_file, "w") as f:
            json.dump(samples, f, indent=2)
        log.log.debug(
            f"Wrote {len(samples)} resource samples to {samples_file}"
        )
    except (IOError, OSError) as e:
        # Don't fail the snippet if we can't write the file
        log.log.warning(f"Failed to write resource samples: {e}")


def add_parser(parser: _SubParsersAction, module_name: str) -> ArgumentParser:
    """Add snippet command parser."""
    return parser.add_parser(
        module_name,
        help="Execute individual snippet tasks",
        description="Run individual tasks as snippets",
        add_help=False,
    )


def snippets_args(parser, argv, profile):
    lastparsers = parser.add_subparsers(dest="snippet")
    parser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=("Path used for the snippet logs. Default: %s" % PYPE_LOGDIR),
    )
    for snippet_name in PYPE_SNIPPETS_MODULES:
        if snippet_name.startswith("_"):
            lastparsers.add_parser(snippet_name, add_help=False)
        else:
            PYPE_SNIPPETS_MODULES[snippet_name].add_parser(lastparsers)
    args, extra = parser.parse_known_args(argv)
    try:
        used_snippet = args.snippet
        if used_snippet in PYPE_SNIPPETS_MODULES.keys():
            profiles = get_profiles({})
            if profile is None:
                profile = _DummyProfile("no-profile")
            elif profile in profiles:
                profile = profiles[profile]
            else:
                available = ", ".join(sorted(profiles)) or "none configured"
                raise ProfileError(
                    "profile '%s' not found (available: %s)"
                    % (profile, available),
                    profile_name=profile,
                )
            log = PypeLogger(used_snippet, args.log, profile)
            if isinstance(profile, _DummyProfile):
                log.log.warning(
                    "No profile selected; running %s without one. If it "
                    "needs namespace programs or profile files it will "
                    "fail." % used_snippet
                )
            log.log.info("Prepare snippet %s" % used_snippet)
            log.log.info("Attempt to execute snippet %s" % used_snippet)

            snippet_obj = PYPE_SNIPPETS_MODULES[used_snippet]

            # Check if GPU monitoring should be enabled.  Resolved through
            # get_requirements so a step whose ncpu or mem was raised by the
            # pipeline YAML, or edited through the API, is monitored and priced
            # on the values that actually applied.  Idempotent: Snippet already
            # applies it, and re-merging the same override dict is a no-op.
            requirements = get_requirements(
                snippet_obj.requirements()
                if hasattr(snippet_obj, "requirements")
                else {}
            )
            gpu_required = requirements.get("gpu", 0) > 0

            # Start resource monitoring with periodic flush
            flush_path = SnippetLogDir(log.__path__).resource_samples
            monitor = ResourceMonitor(
                enable_gpu=gpu_required,
                log=log.log,
                flush_path=flush_path,
                flush_interval=PYPE_MONITOR_FLUSH_INTERVAL,
            )

            monitor.start(os.getpid(), interval=PYPE_MONITOR_INTERVAL)
            resource_stats = {}
            resource_samples = []

            def _on_sigterm(signum, frame):
                # queue cancel / walltime / memory kill: unwind so Command.close()
                # stops the child processes and containers, exit as signalled
                sys.exit(128 + signum)

            signal.signal(signal.SIGTERM, _on_sigterm)

            try:
                # Execute the snippet
                snippet_obj.snippet(lastparsers, extra, profile, log)
                log.log.info(
                    "Snippet %s %s" % (used_snippet, SNIPPET_SUCCESS_MARKER)
                )

                # Stop monitoring and get statistics
                resource_stats, resource_samples = monitor.stop()
                if resource_stats:
                    log.log.info(
                        f"Resource usage: CPU {resource_stats.get('cpu_percent_max', 0):.1f}% max, "
                        f"Memory {resource_stats.get('memory_rss_mb_max', 0):.1f} MB max"
                    )

                # Validate expected result files if enabled (following pipeline.py pattern)
                # Parse arguments using snippet's own argparse to get arg_dict
                try:
                    # One backend for both halves of the data accounting, so
                    # inputs and outputs are measured against the same notion
                    # of where this run's data lives.
                    backend = _resolve_backend(log)

                    # Calculate input data size from the input_manifest.json written
                    # by Command.add_input/add_output during snippet execution
                    input_manifest = SnippetLogDir(
                        log.__path__
                    ).read_input_manifest()
                    input_size = compute_input_size(
                        input_manifest, log, backend
                    )
                    if input_size > 0:
                        log.log.info(
                            f"Input data size: {format_bytes(input_size)}"
                        )

                    # Check if result validation is enabled
                    if (
                        hasattr(snippet_obj, "check_results_enabled")
                        and not snippet_obj.check_results_enabled()
                    ):
                        log.log.debug(
                            f"{SNIPPET_VALIDATION_SKIPPED_MARKER} for snippet {used_snippet}"
                        )
                    else:
                        # Convert arguments to dict format for results() method
                        arg_dict = parse_args_to_dict(extra)

                        # Apply return_args transformation if snippet provides it (for SnippetMd)
                        if hasattr(snippet_obj, "return_args"):
                            arg_dict = snippet_obj.return_args(arg_dict)

                        if arg_dict is not None:
                            results = snippet_obj.results(arg_dict)
                            # Flatten results dict values into list of file paths
                            if isinstance(results, dict):
                                result_files = []
                                for val in results.values():
                                    if isinstance(val, list):
                                        result_files.extend(val)
                                    else:
                                        result_files.append(val)
                            else:
                                result_files = []

                            if result_files:
                                log.log.info(
                                    "Checking result file(s): %s"
                                    % ", ".join(result_files)
                                )
                                file_info = backend.check_outputs(result_files)
                                missing_files = [
                                    f
                                    for f, size in file_info.items()
                                    if size is None
                                ]

                                if missing_files:
                                    error_msg = (
                                        f"Snippet '{used_snippet}' completed but expected result "
                                        f"file(s) not found: {', '.join(missing_files)}"
                                    )
                                    log.log.error(error_msg)
                                    raise SnippetExecutionError(
                                        error_msg, snippet_name=used_snippet
                                    )

                                log.log.info(
                                    "All expected result files created successfully"
                                )

                                output_size = sum(
                                    s for s in file_info.values() if s
                                )
                                if output_size > 0:
                                    log.log.info(
                                        f"Output data size: {format_bytes(output_size)}"
                                    )
                                    if input_size > 0:
                                        ratio = output_size / input_size
                                        log.log.info(
                                            f"Output/Input ratio: {ratio:.2f}x"
                                        )

                                # Write data sizes to JSON file for pipeline runtime
                                write_data_sizes(log, input_size, output_size)

                                # Write resource monitoring data
                                write_resource_stats(log, resource_stats)
                                write_resource_samples(log, resource_samples)
                                write_co2_estimate(
                                    log,
                                    resource_stats,
                                    resource_samples,
                                    monitor,
                                    requirements.get("ncpu"),
                                )
                except AttributeError:
                    # Snippet doesn't have results() method - skip validation
                    log.log.debug(
                        f"Snippet {used_snippet} has no results() method"
                    )

            except (CommandError, SnippetExecutionError) as e:
                # Ensure monitoring is stopped on error
                if monitor.is_running():
                    resource_stats, resource_samples = monitor.stop()
                if resource_stats:
                    # Still write resource data on failure for debugging
                    write_resource_stats(log, resource_stats)
                    write_resource_samples(log, resource_samples)
                    write_co2_estimate(
                        log,
                        resource_stats,
                        resource_samples,
                        monitor,
                        requirements.get("ncpu"),
                    )
                log.log.error(f"Snippet execution failed: {e}")
                sys.exit(1)
            except KeyboardInterrupt:
                log.log.info("Shutdown requested (Ctrl+C)")
                sys.exit(0)
            except Exception as e:
                log.log.error(f"Unexpected error during snippet execution: {e}")
                raise

            return None
        if args.snippet is None:
            return parser.print_help()
        return parser.parse_args(args)
    except IndexError:
        return parser.print_help()


def snippets(parser, module_name, argv, profile):
    args = snippets_args(add_parser(parser, module_name), argv, profile)
    return args
