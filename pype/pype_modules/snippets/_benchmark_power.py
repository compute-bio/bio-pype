import json
import os
import socket

from pype.utils.carbon import benchmark_partition_power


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
        "Benchmark complete: method=%s idle=%.1fW loaded=%.1fW"
        % (result["method"], result["power_idle_w"], result["power_loaded_w"])
    )

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(result, f, indent=2)
