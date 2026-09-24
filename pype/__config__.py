import os

from pype.exceptions import PypeError
from pype.misc import try_import


def load_config(config_file):
    res = {}
    if os.path.isfile(config_file):
        with open(config_file, "rt") as config:
            for line_num, line in enumerate(config, 1):
                # Remove inline comments (# at end of line)
                # But preserve # inside quoted strings
                if "#" in line:
                    # Check if # is inside quotes
                    in_quote = False
                    quote_char = None
                    for i, char in enumerate(line):
                        if char in ('"', "'"):
                            if not in_quote:
                                in_quote = True
                                quote_char = char
                            elif char == quote_char:
                                in_quote = False
                        elif char == "#" and not in_quote:
                            line = line[:i]
                            break

                # Skip full-line comments and empty lines
                if line.startswith("#"):
                    continue
                if not line.strip():
                    continue

                # Parse key=value (handle values with = in them)
                if "=" not in line:
                    continue

                key, val = line.split(
                    "=", 1
                )  # maxsplit=1 to handle = in values

                # Strip whitespace and quotes from value
                val = val.strip()
                val = val.strip('"').strip("'")

                res[key.strip()] = val
    return res


home_dir = os.path.expanduser("~")
PYPE_HOME = os.environ.get("PYPE_HOME") or os.path.join(home_dir, ".bio_pype")
pype_config = os.path.join(PYPE_HOME, "config")

try:
    conf_dict = load_config(pype_config)
except Exception:
    conf_dict = {}


def _as_bool(value):
    """Parse a boolean setting from an env var or the config file.

    Plain ``bool()`` is useless here: every non-empty string is truthy, so
    ``PYPE_TRACEBACK=0`` would enable the setting. Accepts the usual spellings
    and treats anything else as true, so a bare ``PYPE_TRACEBACK=1`` works.
    """
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


env_vars = {
    "PYPE_MODULES": {"default": None, "type": str},
    "PYPE_SNIPPETS": {"default": None, "type": str},
    "PYPE_PROFILES": {"default": None, "type": str},
    "PYPE_PIPELINES": {"default": None, "type": str},
    "PYPE_QUEUES": {"default": None, "type": str},
    "PYPE_REGISTRY": {
        "default": "https://codeberg.org/bio-pype/workflows-registry.git",
        "type": str,
    },
    # Counts, so int here rather than in every consumer. Declaring a numeric
    # setting as str pushes the conversion onto each of them and holds only
    # while every one remembers: parallel.py did, and the three queues reading
    # PYPE_MAX_JOBS_IN_QUEUE did not. PYPE_MEM stays str, it carries a unit.
    "PYPE_NCPU": {"default": None, "type": int},
    "PYPE_GPU": {"default": None, "type": int},
    "PYPE_NPU": {"default": None, "type": int},
    # int, not str: every queue uses it as a number (a cap to subtract a
    # running count from), and read as a string it reached
    # `max_jobs - current` and raised TypeError there instead.
    "PYPE_MAX_JOBS_IN_QUEUE": {"default": None, "type": int},
    "PYPE_MEM": {"default": None, "type": str},
    "PYPE_TMP": {"default": "/tmp", "type": str},
    "PYPE_LOGDIR": {"default": None, "type": str},
    "PYPE_CONDA": {"default": "conda", "type": str},
    "PYPE_DOCKER": {"default": "docker", "type": str},
    "PYPE_PULL_TIMEOUT": {"default": 3600, "type": int},
    "PYPE_MONITOR_INTERVAL": {"default": 1.0, "type": float},
    "PYPE_MONITOR_FLUSH_INTERVAL": {"default": 5.0, "type": float},
    "PYPE_QUEUE_POLL_INTERVAL": {"default": 10, "type": int},
    "PYPE_QUEUE_ACCOUNT": {"default": None, "type": str},
    "PYPE_QUEUE_PARTITION": {"default": None, "type": str},
    "PYPE_QUEUE_PARTITIONS_CONFIG": {"default": None, "type": str},
    "PYPE_SINGULARITY_CACHE": {"default": os.getcwd(), "type": str},
    "PYPE_EDITOR": {"default": os.environ.get("EDITOR", "vi"), "type": str},
    # Show the Python traceback for pype's own errors instead of just the
    # message. Off by default: a pype error describes a problem with a
    # snippet, pipeline or profile, and the stack is only useful when
    # debugging bio_pype itself.
    "PYPE_TRACEBACK": {"default": False, "type": _as_bool},
    "COMPUTE_BIO_API_URL": {
        "default": "https://app.compute.bio/api/v1",
        "type": str,
    },
    "COMPUTE_BIO_TOKEN": {"default": None, "type": str},
    # Carbon tracking (optional)
    "ENTSOE_API_KEY": {"default": None, "type": str},
    "ELECTRICITY_MAPS_API_KEY": {"default": None, "type": str},
    "OPENELECTRICITY_API_KEY": {"default": None, "type": str},
    "PYPE_CARBON_COUNTRY": {"default": None, "type": str},
    "PYPE_CARBON_FALLBACK_G_PER_KWH": {"default": 300.0, "type": float},
    # "worker" (default), "coordinator", or "follower". Only a cloud queue
    # sets "follower", on the instance it creates: the carbon cache there is
    # local to that host and seeded by the coordinator, so a follower must
    # never call the API itself.
    "PYPE_CARBON_ROLE": {"default": "worker", "type": str},
    # Watts per logical CPU, idle and at full load, as reported by the
    # _benchmark_power snippet.  The defaults describe a data-centre CPU core
    # and err high: pype runs in data centres, and an over-estimate is the
    # safer error for a carbon figure.  Measure and set them per site.
    "PYPE_POWER_IDLE_W": {"default": 2.0, "type": float},
    "PYPE_POWER_LOADED_W": {"default": 6.0, "type": float},
    "PYPE_CO2EQ_SRC": {"default": None, "type": str},
    # Overlay execution mode
    "PYPE_OVERLAY_MODE": {"default": "direct", "type": str},
    "PYPE_OVERLAY_SCRATCH": {"default": "/tmp/pype-overlay", "type": str},
    # Cloud snapshot registry (Scaleway block-volume snapshot → path mapping)
    "PYPE_SNAPSHOT_REGISTRY": {"default": None, "type": str},
}
env_dict = {}

ignore_single_module = False
ignore_root_modules = False


def coerce_setting(name, value, source):
    """Apply a setting's declared type, naming the setting when it fails.

    This runs at import, before any logger exists, so an uncaught conversion
    error surfaced as a bare `ValueError: invalid literal for int()` with
    nothing saying which variable was wrong or where it came from.

    Failing is deliberate: falling back to the default would ignore a value
    the user explicitly set, and they would find out from behaviour rather
    than from a message.
    """
    want = env_vars[name]["type"]
    try:
        return want(value)
    except (TypeError, ValueError) as e:
        raise PypeError(
            f"{name} is set to {value!r} in {source}, which is not a valid "
            f"{want.__name__}: {e}"
        ) from e


for env_var in env_vars.keys():
    val = os.environ.get(env_var)
    if val is not None:
        env_dict[env_var] = coerce_setting(
            env_var, val, "the environment"
        )
    else:
        env_dict[env_var] = env_vars[env_var]["default"]

for env_var, env_val in env_dict.items():
    if env_val and env_var == "PYPE_MODULES":
        ignore_single_module = True
    elif env_val and env_var in [
        "PYPE_SNIPPETS",
        "PYPE_PROFILES",
        "PYPE_PIPELINES",
        "PYPE_QUEUES",
    ]:
        ignore_root_modules = True
    elif os.environ.get(env_var) is None and env_var in conf_dict.keys():
        if ignore_single_module and env_var in [
            "PYPE_SNIPPETS",
            "PYPE_PROFILES",
            "PYPE_PIPELINES",
            "PYPE_QUEUES",
        ]:
            continue
        env_dict[env_var] = coerce_setting(
            env_var, conf_dict[env_var], "the pype config file"
        )

PYPE_SNIPPETS = None
PYPE_PROFILES = None
PYPE_PIPELINES = None
PYPE_QUEUES = None


def get_default_base():
    base = os.path.dirname(os.path.abspath(__file__))
    return base


DEFAULT_PYPE_MODULES_PATH = os.path.join(get_default_base(), "pype_modules")


def import_and_default(module_path, module_name, default_base):
    """Import module with fallback to default.

    If module_path doesn't exist, returns default module directly.
    If module_path exists, extends its __path__ with default paths
    to allow fallback module discovery.

    Args:
        module_path: Path to custom module (e.g., /path/to/queues)
        module_name: Name of module to import (e.g., 'queues')
        default_base: Path to default modules (e.g., pype/pype_modules)

    Returns:
        Imported module with fallback paths configured
    """
    mod_default = try_import(default_base, module_name)

    if module_path:
        # Only load custom module if the path actually exists
        # This prevents creating empty directories that shadow defaults
        if os.path.exists(module_path):
            base, name = os.path.split(os.path.abspath(module_path))
            mod = try_import(base, name)
            # Extend module search path with default paths for fallback discovery
            mod.__path__.extend(mod_default.__path__)
            return mod
        # Custom path doesn't exist, use default only

    return mod_default


if env_dict["PYPE_MODULES"]:
    PYPE_SNIPPETS = import_and_default(
        os.path.join(env_dict["PYPE_MODULES"], "snippets"),
        "snippets",
        DEFAULT_PYPE_MODULES_PATH,
    )
    PYPE_PROFILES = import_and_default(
        os.path.join(env_dict["PYPE_MODULES"], "profiles"),
        "profiles",
        DEFAULT_PYPE_MODULES_PATH,
    )
    PYPE_PIPELINES = import_and_default(
        os.path.join(env_dict["PYPE_MODULES"], "pipelines"),
        "pipelines",
        DEFAULT_PYPE_MODULES_PATH,
    )
    PYPE_QUEUES = import_and_default(
        os.path.join(env_dict["PYPE_MODULES"], "queues"),
        "queues",
        DEFAULT_PYPE_MODULES_PATH,
    )
if not PYPE_SNIPPETS or (env_dict["PYPE_SNIPPETS"] and ignore_root_modules):
    PYPE_SNIPPETS = import_and_default(
        env_dict["PYPE_SNIPPETS"], "snippets", DEFAULT_PYPE_MODULES_PATH
    )
if not PYPE_PROFILES or (env_dict["PYPE_PROFILES"] and ignore_root_modules):
    PYPE_PROFILES = import_and_default(
        env_dict["PYPE_PROFILES"], "profiles", DEFAULT_PYPE_MODULES_PATH
    )
if not PYPE_PIPELINES or (env_dict["PYPE_PIPELINES"] and ignore_root_modules):
    PYPE_PIPELINES = import_and_default(
        env_dict["PYPE_PIPELINES"], "pipelines", DEFAULT_PYPE_MODULES_PATH
    )
if not PYPE_QUEUES or (env_dict["PYPE_QUEUES"] and ignore_root_modules):
    PYPE_QUEUES = import_and_default(
        env_dict["PYPE_QUEUES"], "queues", DEFAULT_PYPE_MODULES_PATH
    )

# NOTE: This is NOT the correct way to fix TMP issues.
# While it may seem reasonable for some tools, this approach
# breaks setups where TMPDIR is dynamically assigned by the cluster
# (e.g., to a fast tmpfs). Forcing a fixed TMP location from the parent
# process prevents the system from using this optimized mechanism.
#
# os.environ["TMPDIR"] = str(env_dict["PYPE_TMP"])

PYPE_TMP = env_dict["PYPE_TMP"]
PYPE_LOGDIR = env_dict["PYPE_LOGDIR"] or os.path.join(PYPE_HOME, "logs")
PYPE_REGISTRY = env_dict["PYPE_REGISTRY"]
PYPE_CONDA = env_dict["PYPE_CONDA"]
PYPE_DOCKER = env_dict["PYPE_DOCKER"]
PYPE_PULL_TIMEOUT = env_dict["PYPE_PULL_TIMEOUT"]
PYPE_SINGULARITY_CACHE = env_dict["PYPE_SINGULARITY_CACHE"]
PYPE_MEM = env_dict["PYPE_MEM"]
PYPE_NCPU = env_dict["PYPE_NCPU"]
PYPE_GPU = env_dict["PYPE_GPU"]
PYPE_NPU = env_dict["PYPE_NPU"]
PYPE_MAX_JOBS_IN_QUEUE = env_dict["PYPE_MAX_JOBS_IN_QUEUE"]
PYPE_MONITOR_INTERVAL = env_dict["PYPE_MONITOR_INTERVAL"]
PYPE_MONITOR_FLUSH_INTERVAL = env_dict["PYPE_MONITOR_FLUSH_INTERVAL"]
PYPE_QUEUE_POLL_INTERVAL = env_dict["PYPE_QUEUE_POLL_INTERVAL"]
PYPE_QUEUE_ACCOUNT = env_dict["PYPE_QUEUE_ACCOUNT"]
PYPE_QUEUE_PARTITION = env_dict["PYPE_QUEUE_PARTITION"]
PYPE_QUEUE_PARTITIONS_CONFIG = env_dict["PYPE_QUEUE_PARTITIONS_CONFIG"]
PYPE_EDITOR = env_dict["PYPE_EDITOR"]
PYPE_TRACEBACK = env_dict["PYPE_TRACEBACK"]

# compute.bio API integration (optional)
# Set these environment variables or add to ~/.bio_pype/config to enable API monitoring
COMPUTE_BIO_API_URL = env_dict["COMPUTE_BIO_API_URL"]
COMPUTE_BIO_TOKEN = env_dict["COMPUTE_BIO_TOKEN"]

ENTSOE_API_KEY = env_dict["ENTSOE_API_KEY"]
ELECTRICITY_MAPS_API_KEY = env_dict["ELECTRICITY_MAPS_API_KEY"]
OPENELECTRICITY_API_KEY = env_dict["OPENELECTRICITY_API_KEY"]
PYPE_CARBON_COUNTRY = env_dict["PYPE_CARBON_COUNTRY"]
PYPE_CARBON_FALLBACK_G_PER_KWH = env_dict["PYPE_CARBON_FALLBACK_G_PER_KWH"]
PYPE_CARBON_ROLE = env_dict["PYPE_CARBON_ROLE"]
PYPE_POWER_IDLE_W = env_dict["PYPE_POWER_IDLE_W"]
PYPE_POWER_LOADED_W = env_dict["PYPE_POWER_LOADED_W"]
PYPE_CO2EQ_SRC = env_dict["PYPE_CO2EQ_SRC"]
# Directory, not a file: one small JSON per region per hour, written with
# os.replace.  It replaced a SQLite database whose schema changes silently
# broke every worker until the file was deleted by hand.
PYPE_CARBON_CACHE = os.path.join(PYPE_HOME, "carbon_cache")
PYPE_OVERLAY_MODE = env_dict["PYPE_OVERLAY_MODE"]
PYPE_OVERLAY_SCRATCH = env_dict["PYPE_OVERLAY_SCRATCH"]
PYPE_SNAPSHOT_REGISTRY = env_dict["PYPE_SNAPSHOT_REGISTRY"]


def reload_env_config(*names):
    """Reload plain env-var-backed config variables from the current os.environ.

    Use this when environment variables are restored after initial config load
    (e.g. during pipeline resume) so that downstream imports get the updated values.
    Only works for variables tracked in env_vars; module-object vars like PYPE_QUEUES
    need their own dedicated reload methods.

    Args:
        *names: Variable names to reload (must be keys in env_vars)
    """
    g = globals()
    for name in names:
        if name not in env_vars:
            continue
        val = os.environ.get(name)
        g[name] = (
            env_vars[name]["type"](val)
            if val is not None
            else env_vars[name]["default"]
        )


def reload_pype_queues():
    """Reload PYPE_QUEUES module after environment variable changes.

    This is useful when environment variables (like PYPE_MODULES) are changed
    after initial import, such as during pipeline resume operations.

    Returns:
        Reloaded PYPE_QUEUES module
    """
    global PYPE_QUEUES

    reload_env_config(
        "PYPE_QUEUE_POLL_INTERVAL",
        "PYPE_QUEUE_ACCOUNT",
        "PYPE_QUEUE_PARTITION",
        "PYPE_QUEUE_PARTITIONS_CONFIG",
        "PYPE_MAX_JOBS_IN_QUEUE",
    )

    pype_modules = os.environ.get("PYPE_MODULES")

    if pype_modules:
        PYPE_QUEUES = import_and_default(
            os.path.join(pype_modules, "queues"),
            "queues",
            DEFAULT_PYPE_MODULES_PATH,
        )
    else:
        PYPE_QUEUES = import_and_default(
            os.environ.get("PYPE_QUEUES"), "queues", DEFAULT_PYPE_MODULES_PATH
        )

    return PYPE_QUEUES


def reload_pype_pipelines():
    """Reload PYPE_PIPELINES module after environment variable changes.

    This is useful when environment variables (like PYPE_MODULES) are changed
    after initial import, such as during pipeline resume operations.

    Returns:
        Reloaded PYPE_PIPELINES module
    """
    global PYPE_PIPELINES

    pype_modules = os.environ.get("PYPE_MODULES")

    if pype_modules:
        PYPE_PIPELINES = import_and_default(
            os.path.join(pype_modules, "pipelines"),
            "pipelines",
            DEFAULT_PYPE_MODULES_PATH,
        )
    else:
        PYPE_PIPELINES = import_and_default(
            os.environ.get("PYPE_PIPELINES"),
            "pipelines",
            DEFAULT_PYPE_MODULES_PATH,
        )

    return PYPE_PIPELINES


def reload_pype_snippets():
    """Reload PYPE_SNIPPETS module after environment variable changes.

    This is useful when environment variables (like PYPE_MODULES) are changed
    after initial import, such as during pipeline resume operations.

    Returns:
        Reloaded PYPE_SNIPPETS module
    """
    global PYPE_SNIPPETS

    pype_modules = os.environ.get("PYPE_MODULES")

    if pype_modules:
        PYPE_SNIPPETS = import_and_default(
            os.path.join(pype_modules, "snippets"),
            "snippets",
            DEFAULT_PYPE_MODULES_PATH,
        )
    else:
        PYPE_SNIPPETS = import_and_default(
            os.environ.get("PYPE_SNIPPETS"),
            "snippets",
            DEFAULT_PYPE_MODULES_PATH,
        )

    return PYPE_SNIPPETS
