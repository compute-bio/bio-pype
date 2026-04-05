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

import json
import os
import sys

from pype.__config__ import PYPE_LOGDIR
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.exceptions import CommandError, SnippetExecutionError
from pype.logger import PypeLogger
from pype.modules.profiles import get_profiles
from pype.utils.resource_monitor import ResourceMonitor
from pype.utils.snippets import snippets_modules_list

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


def calculate_input_size(args_list):
    """Calculate total size of input files from argument list.

    Args:
        args_list: List of arguments like ['--out', '/path', '--f1', '/file', ...]

    Returns:
        Total size in bytes of all input files found in arguments
    """
    total_size = 0
    i = 0
    while i < len(args_list):
        # Check if this is an argument flag (--* or -*)
        if args_list[i].startswith("--") or args_list[i].startswith("-"):
            # Check if there's a value following this flag
            if i + 1 < len(args_list) and not args_list[i + 1].startswith("-"):
                # Check if the value is a file
                potential_file = args_list[i + 1]
                if os.path.isfile(potential_file):
                    try:
                        total_size += os.path.getsize(potential_file)
                    except OSError:
                        pass  # Skip files we can't access
                i += 2  # Skip flag and its value
            else:
                i += 1  # Just skip the flag (boolean flag with no value)
        else:
            # Positional argument - check if it's a file
            if os.path.isfile(args_list[i]):
                try:
                    total_size += os.path.getsize(args_list[i])
                except OSError:
                    pass  # Skip files we can't access
            i += 1
    return total_size


def calculate_output_size(file_list):
    """Calculate total size of output files.

    Args:
        file_list: List of output file paths

    Returns:
        Total size in bytes of all output files
    """
    total_size = 0
    for filepath in file_list:
        if os.path.isfile(filepath):
            try:
                total_size += os.path.getsize(filepath)
            except OSError:
                pass  # Skip files we can't access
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
    data_sizes_file = os.path.join(log.__path__, "data_sizes.json")
    data = {
        "input_size_bytes": input_size,
        "output_size_bytes": output_size,
        "input_size_human": format_bytes(input_size) if input_size > 0 else "0 B",
        "output_size_human": format_bytes(output_size) if output_size > 0 else "0 B",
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
    resource_file = os.path.join(log.__path__, "resource_consumption.json")
    try:
        with open(resource_file, "w") as f:
            json.dump(resource_stats, f, indent=2)
        log.log.debug(f"Wrote resource consumption to {resource_file}")
    except (IOError, OSError) as e:
        # Don't fail the snippet if we can't write the file
        log.log.warning(f"Failed to write resource consumption: {e}")


def write_co2_estimate(log, resource_stats, resource_samples):
    """Merge CO2eq footprint into ``resource_consumption.json``.

    Computes the estimate and writes it under a ``"co2"`` key in
    *resource_stats*, then rewrites ``resource_consumption.json``.

    Uses the timeline-matched method when *resource_samples* have embedded
    ``co2_g_per_kwh`` values (written by ``ResourceMonitor`` at collection
    time).  Falls back to the summary-based method using the static country
    default when no samples are available.

    Does nothing if carbon tracking is not configured (``PYPE_CARBON_COUNTRY``
    unset).  Never raises — failures are logged as warnings.
    """
    from pype.__config__ import (
        PYPE_CARBON_COUNTRY,
        PYPE_CARBON_CPU_TDP_W,
        PYPE_CO2EQ_SRC,
        PYPE_POWER_IDLE_W,
        PYPE_POWER_LOADED_W,
    )
    from pype.utils.carbon import COUNTRY_DEFAULTS, estimate_job_co2, estimate_job_co2_from_samples

    region = PYPE_CARBON_COUNTRY
    if not region:
        return

    partition_config = None
    if PYPE_POWER_IDLE_W is not None and PYPE_POWER_LOADED_W is not None:
        partition_config = {
            "power_idle_w": PYPE_POWER_IDLE_W,
            "power_loaded_w": PYPE_POWER_LOADED_W,
        }

    try:
        if resource_samples and len(resource_samples) >= 2:
            co2 = estimate_job_co2_from_samples(
                resource_samples,
                cpu_tdp_w=PYPE_CARBON_CPU_TDP_W,
                partition_config=partition_config,
            )
        else:
            co2 = {}

        if not co2 and resource_stats:
            intensity = COUNTRY_DEFAULTS.get(region, COUNTRY_DEFAULTS["EU"])
            co2 = estimate_job_co2(
                resource_stats, intensity,
                cpu_tdp_w=PYPE_CARBON_CPU_TDP_W,
                partition_config=partition_config,
            )
            co2["method"] = "summary"

        if co2:
            co2["region"] = region
            co2["provider"] = PYPE_CO2EQ_SRC
            resource_stats["co2"] = co2
            resource_file = os.path.join(log.__path__, "resource_consumption.json")
            with open(resource_file, "w") as f:
                json.dump(resource_stats, f, indent=2)
            log.log.debug(
                f"CO2 estimate: {co2.get('co2_g', 0):.4f} gCO2eq "
                f"({co2.get('energy_kwh', 0)*1000:.4f} Wh), "
                f"intensity {co2.get('carbon_intensity_g_per_kwh', 0):.0f} gCO2eq/kWh [{region}]"
            )
    except Exception as e:
        log.log.warning(f"Failed to write CO2 estimate: {e}")


def write_resource_samples(log, samples):
    """Write full time-series resource samples to JSON file.

    Args:
        log: PypeLogger instance with __path__ attribute
        samples: List of sample dicts with timestamp and metrics
    """
    samples_file = os.path.join(log.__path__, "resource_samples.json")
    try:
        with open(samples_file, "w") as f:
            json.dump(samples, f, indent=2)
        log.log.debug(f"Wrote {len(samples)} resource samples to {samples_file}")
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
        PYPE_SNIPPETS_MODULES[snippet_name].add_parser(lastparsers)
    args, extra = parser.parse_known_args(argv)
    try:
        used_snippet = args.snippet
        if used_snippet in PYPE_SNIPPETS_MODULES.keys():
            profile = get_profiles({})[profile]
            log = PypeLogger(used_snippet, args.log, profile)
            log.log.info("Prepare snippet %s" % used_snippet)
            log.log.info("Attempt to execute snippet %s" % used_snippet)

            snippet_obj = PYPE_SNIPPETS_MODULES[used_snippet]

            # Check if GPU monitoring should be enabled
            requirements = (
                snippet_obj.requirements()
                if hasattr(snippet_obj, "requirements")
                else {}
            )
            gpu_required = requirements.get("gpu", 0) > 0

            # Start resource monitoring with periodic flush
            from pype.__config__ import (
                COMPUTE_BIO_API_URL,
                COMPUTE_BIO_TOKEN,
                ELECTRICITY_MAPS_API_KEY,
                ENTSOE_API_KEY,
                PYPE_CARBON_CACHE,
                PYPE_CARBON_COUNTRY,
                PYPE_CO2EQ_SRC,
                PYPE_MONITOR_FLUSH_INTERVAL,
            )

            # Build a carbon intensity function if tracking is configured.
            # Uses an in-memory hour cache so the hot path (same hour) is free —
            # only the first sample of each new hour touches SQLite / the API.
            intensity_fn = None
            if PYPE_CARBON_COUNTRY:
                import datetime as _dt
                from pype.utils.carbon import CarbonCache as _CarbonCache
                _carbon_cache = _CarbonCache(PYPE_CARBON_CACHE)
                _last_hour = [None]   # list for closure mutability
                _last_value = [None]

                def intensity_fn():
                    now = _dt.datetime.now(_dt.timezone.utc)
                    hour = now.replace(minute=0, second=0, microsecond=0)
                    if _last_hour[0] == hour and _last_value[0] is not None:
                        return _last_value[0]
                    val = _carbon_cache.get_or_fetch(
                        PYPE_CARBON_COUNTRY,
                        compute_bio_url=COMPUTE_BIO_API_URL,
                        compute_bio_token=COMPUTE_BIO_TOKEN,
                        entsoe_api_key=ENTSOE_API_KEY,
                        electricity_maps_api_key=ELECTRICITY_MAPS_API_KEY,
                        providers=PYPE_CO2EQ_SRC,
                    )
                    _last_hour[0] = hour
                    _last_value[0] = val
                    return val

            flush_path = os.path.join(log.__path__, "resource_samples.json")
            monitor = ResourceMonitor(
                enable_gpu=gpu_required,
                log=log.log,
                flush_path=flush_path,
                flush_interval=PYPE_MONITOR_FLUSH_INTERVAL,
                intensity_fn=intensity_fn,
            )

            monitor.start(os.getpid(), interval=1.0)
            resource_stats = {}
            resource_samples = []

            try:
                # Execute the snippet
                snippet_obj.snippet(lastparsers, extra, profile, log)
                log.log.info("Snippet %s executed successfully" % used_snippet)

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
                    # Calculate input data size
                    input_size = calculate_input_size(extra)
                    if input_size > 0:
                        log.log.info(f"Input data size: {format_bytes(input_size)}")

                    # Check if result validation is enabled
                    if (
                        hasattr(snippet_obj, "check_results_enabled")
                        and not snippet_obj.check_results_enabled()
                    ):
                        log.log.debug(
                            f"Result file validation disabled for snippet {used_snippet}"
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
                                missing_files = [
                                    f for f in result_files if not os.path.isfile(f)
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

                                # Calculate and log output data size
                                output_size = calculate_output_size(result_files)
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
                                write_co2_estimate(log, resource_stats, resource_samples)
                except AttributeError:
                    # Snippet doesn't have results() method - skip validation
                    log.log.debug(f"Snippet {used_snippet} has no results() method")

            except (CommandError, SnippetExecutionError) as e:
                # Ensure monitoring is stopped on error
                if monitor.is_running():
                    resource_stats, resource_samples = monitor.stop()
                if resource_stats:
                    # Still write resource data on failure for debugging
                    write_resource_stats(log, resource_stats)
                    write_resource_samples(log, resource_samples)
                    write_co2_estimate(log, resource_stats, resource_samples)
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
