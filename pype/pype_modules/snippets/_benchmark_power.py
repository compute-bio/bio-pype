import json
import os
import socket

from pype.utils.carbon import benchmark_partition_power

# Above this 1-minute load average the machine is doing something else and the
# idle measurement is not trustworthy.  Deliberately loose: a login shell and a
# monitoring agent should not trip it.
_BUSY_LOADAVG = 0.5


def requirements():
    return {
        "type": "exclusive",
        "time": "00:10:00",
    }


def results(argv):
    try:
        output = argv["--output"]
    except KeyError:
        output = argv["-o"]
    return {"benchmark": output}


def add_parser(subparsers, module_name):
    return subparsers.add_parser(
        module_name,
        help="Measure node idle/loaded power for partition config",
        add_help=False,
    )


def benchmark_power_args(parser, argv):
    parser.add_argument(
        "-o",
        "--output",
        dest="output",
        type=str,
        required=True,
        help="Path to write benchmark result JSON",
    )
    parser.add_argument(
        "--duration",
        dest="duration",
        type=float,
        default=20.0,
        help="Seconds per measurement phase (default: 20)",
    )
    return parser.parse_args(argv)


def _benchmark_power(subparsers, module_name, argv, profile, log):
    args = benchmark_power_args(add_parser(subparsers, module_name), argv)

    log.log.info("Starting power benchmark on node %s" % socket.gethostname())
    # The idle phase measures whatever the machine draws, so anything else
    # running is folded into power_idle_w and silently narrows the range every
    # later estimate interpolates over.  Say so now rather than let a bad
    # constant propagate into every run that uses it.
    try:
        load1 = os.getloadavg()[0]
        if load1 > _BUSY_LOADAVG:
            log.log.warning(
                "Load average is %.2f: this machine is not idle, so the "
                "measured idle power will be too high and the idle-to-loaded "
                "range too narrow. Re-run when nothing else is scheduled."
                % load1
            )
    except (AttributeError, OSError) as e:
        log.log.info(
            "Could not read the load average, so the machine cannot be "
            "checked for other activity before measuring idle power: %s" % e
        )

    result = benchmark_partition_power(duration_s=args.duration)
    result["node"] = socket.gethostname()

    if result["method"] == "tdp_estimate":
        rapl_exists = os.path.isdir("/sys/class/powercap/intel-rapl")
        if rapl_exists:
            log.log.warning(
                "RAPL interface exists but energy_uj is not readable (permission denied). "
                "Add user to the power group or run: "
                "sudo chmod o+r /sys/class/powercap/intel-rapl/*/energy_uj"
            )
        else:
            log.log.warning(
                "RAPL interface not available on this node — duration ignored, "
                "values are TDP estimates only. Run on a bare-metal worker node "
                "with /sys/class/powercap/intel-rapl exposed for measured results."
            )
    log.log.info(
        "Benchmark complete: method=%s, %d logical CPUs, "
        "whole package idle=%.1fW loaded=%.1fW"
        % (
            result["method"],
            result["cpu_count"],
            result["power_idle_w"],
            result["power_loaded_w"],
        )
    )
    # What the settings actually take, so it can be copied straight out of the
    # log without anyone having to divide by the core count themselves.
    log.log.info(
        "Set: PYPE_POWER_IDLE_W=%s PYPE_POWER_LOADED_W=%s"
        % (
            result["power_idle_w_per_core"],
            result["power_loaded_w_per_core"],
        )
    )

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(result, f, indent=2)
