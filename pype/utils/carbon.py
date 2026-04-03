"""CO2eq footprint estimation for pipeline steps and workflows.

Estimates CO2 emissions from resource consumption telemetry using a
simple CPU/GPU power model combined with an electricity carbon intensity
value (gCO2eq/kWh).

Carbon intensity is derived from the ENTSO-E generation mix when the
optional ``entsoe-py`` package is installed and an API key is configured
(``ENTSOE_API_KEY`` env var or ``~/.bio_pype/config``).  Without it, a
static per-country average is used as a fallback.

Public API
----------
get_current_co2eq(api_key, country_code) -> float | None
    Fetch live carbon intensity (gCO2eq/kWh) from ENTSO-E.

estimate_energy_kwh(resource_consumption, cpu_tdp_w, partition_config) -> float
    Compute energy (kWh) from a resource_consumption summary dict.

estimate_job_co2(resource_consumption, carbon_intensity_g_per_kwh, ...) -> dict
    Combine energy estimate with intensity to get gCO2eq for a single job.

estimate_workflow_co2(runtime, carbon_intensity_g_per_kwh, ...) -> dict
    Aggregate CO2 across all jobs in a pipeline_runtime dict.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, Optional

# ---------------------------------------------------------------------------
# Emission factors (gCO2eq/kWh) — IPCC AR5 / EMBER values
# ---------------------------------------------------------------------------

EMISSION_FACTORS: Dict[str, float] = {
    "Fossil Hard coal": 820,
    "Fossil Brown coal/Lignite": 1000,
    "Fossil Gas": 490,
    "Fossil Oil": 650,
    "Nuclear": 12,
    "Wind Onshore": 11,
    "Wind Offshore": 12,
    "Solar": 41,
    "Hydro Run-of-river and poundage": 24,
    "Hydro Water Reservoir": 24,
    "Biomass": 230,
    "Other renewable": 50,
    "Other": 300,
    "Waste": 330,
}

# Static country averages (gCO2eq/kWh) used when ENTSO-E is unavailable.
# Values approximate 2023 national averages; update as needed.
COUNTRY_DEFAULTS: Dict[str, float] = {
    "AT": 158,
    "BE": 178,
    "BG": 387,
    "CH": 28,
    "CZ": 442,
    "DE": 385,
    "DE_LU": 385,
    "DK": 160,
    "DK1": 160,
    "DK2": 200,
    "ES": 202,
    "FI": 98,
    "FR": 85,
    "GR": 390,
    "HR": 193,
    "HU": 238,
    "IE": 350,
    "IT": 370,
    "NL": 290,
    "NO": 26,
    "NO2": 26,
    "PL": 756,
    "PT": 174,
    "RO": 280,
    "SE": 46,
    "SI": 230,
    "SK": 135,
    "UK": 225,
    "EU": 300,  # rough EU-27 average
}

# Memory power: ~0.375 W per GB (DRAM TDP estimate)
_MEMORY_W_PER_GB: float = 0.375


# ---------------------------------------------------------------------------
# ENTSO-E live query
# ---------------------------------------------------------------------------


def get_current_co2eq(api_key: str, country_code: str = "EU") -> Optional[float]:
    """Return the current carbon intensity (gCO2eq/kWh) for *country_code*.

    Queries the ENTSO-E Transparency Platform for the most recent complete
    hourly generation mix, then applies ``EMISSION_FACTORS`` to compute a
    weighted average intensity.

    Requires the ``entsoe-py`` package and a valid ENTSO-E API key (free
    registration at transparency.entsoe.eu).

    Returns ``None`` if entsoe-py is not installed, the API call fails, or
    the generation data is unavailable.
    """
    try:
        import pandas as pd
        from entsoe import EntsoePandasClient
    except ImportError:
        return None

    try:
        client = EntsoePandasClient(api_key=api_key)
        now = pd.Timestamp.now(tz="Europe/Brussels")
        start = now - pd.Timedelta(hours=2)

        generation = client.query_generation(country_code, start=start, end=now)
        if generation is None or generation.empty:
            return None

        latest = generation.iloc[-1]
        total_mw = latest.sum()
        if total_mw == 0:
            return None

        co2eq = sum(
            (latest.get(src, 0) / total_mw) * factor
            for src, factor in EMISSION_FACTORS.items()
        )
        return round(co2eq, 1)
    except Exception:  # network errors, API errors, data shape changes
        return None


# ---------------------------------------------------------------------------
# Power model
# ---------------------------------------------------------------------------


def estimate_power_w(
    resource_consumption: Dict[str, Any],
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> float:
    """Estimate mean power draw (W) for a job from resource consumption stats.

    CPU power is interpolated between idle and loaded bounds when
    *partition_config* provides ``power_idle_w`` / ``power_loaded_w``;
    otherwise ``cpu_tdp_w`` is scaled by mean CPU utilisation fraction.
    GPU power uses the measured ``gpu_power_w_avg`` when available.
    Memory power is estimated at ``_MEMORY_W_PER_GB`` W/GB.

    Args:
        resource_consumption: Summary dict from ResourceMonitor (keys:
            ``cpu_percent_avg``, ``memory_rss_mb_avg``, ``gpu_power_w_avg``).
        cpu_tdp_w: Total CPU package TDP in watts (fallback when no
            partition config is given).
        partition_config: Optional site-config fragment for the partition the
            job ran on.  Expected keys: ``power_idle_w``, ``power_loaded_w``.
            If absent the simple TDP model is used.

    Returns:
        Estimated mean power in watts.
    """
    cpu_util = resource_consumption.get("cpu_percent_avg", 0.0) / 100.0
    cpu_util = max(0.0, min(cpu_util, 1.0))  # clamp to [0, 1]

    # CPU
    if partition_config and "power_idle_w" in partition_config and "power_loaded_w" in partition_config:
        idle = float(partition_config["power_idle_w"])
        loaded = float(partition_config["power_loaded_w"])
        cpu_power = idle + (loaded - idle) * cpu_util
    else:
        cpu_power = cpu_tdp_w * cpu_util

    # GPU (measured)
    gpu_power = resource_consumption.get("gpu_power_w_avg", 0.0) or 0.0

    # Memory
    mem_gb = resource_consumption.get("memory_rss_mb_avg", 0.0) / 1024.0
    mem_power = mem_gb * _MEMORY_W_PER_GB

    return cpu_power + gpu_power + mem_power


# ---------------------------------------------------------------------------
# Per-job CO2 estimate
# ---------------------------------------------------------------------------


def estimate_job_co2(
    resource_consumption: Dict[str, Any],
    carbon_intensity_g_per_kwh: float,
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Estimate CO2eq for a single job.

    Args:
        resource_consumption: ResourceMonitor summary dict.
        carbon_intensity_g_per_kwh: Electricity carbon intensity in gCO2eq/kWh.
        cpu_tdp_w: CPU package TDP fallback.
        partition_config: Optional partition power envelope.

    Returns:
        Dict with keys ``energy_kwh``, ``co2_g``, ``carbon_intensity_g_per_kwh``,
        ``power_w``, ``duration_seconds``.
    """
    duration_s = resource_consumption.get("duration_seconds", 0.0)
    power_w = estimate_power_w(resource_consumption, cpu_tdp_w, partition_config)
    energy_kwh = (power_w * duration_s) / 3_600_000.0  # W·s → kWh
    co2_g = energy_kwh * carbon_intensity_g_per_kwh

    return {
        "energy_kwh": round(energy_kwh, 6),
        "co2_g": round(co2_g, 4),
        "carbon_intensity_g_per_kwh": carbon_intensity_g_per_kwh,
        "power_w": round(power_w, 2),
        "duration_seconds": duration_s,
    }


# ---------------------------------------------------------------------------
# Workflow-level rollup
# ---------------------------------------------------------------------------


def estimate_workflow_co2(
    runtime: Dict[str, Any],
    carbon_intensity_g_per_kwh: float,
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Aggregate CO2eq across all jobs in a pipeline runtime dict.

    *runtime* is the in-memory representation of ``pipeline_runtime.yaml``
    (a flat dict of run_id → job record).  Each job record may contain a
    ``resource_consumption`` sub-dict written by ResourceMonitor.

    Args:
        runtime: Pipeline runtime dict (keyed by run_id).
        carbon_intensity_g_per_kwh: Intensity used for all jobs.
        cpu_tdp_w: CPU TDP fallback.
        partition_config: Optional partition power envelope.

    Returns:
        Dict with ``total_co2_g``, ``total_energy_kwh``, ``job_count``,
        ``jobs`` (per-run_id breakdown), ``carbon_intensity_g_per_kwh``.
    """
    total_co2_g = 0.0
    total_energy_kwh = 0.0
    jobs: Dict[str, Any] = {}

    for run_id, job in runtime.items():
        rc = job.get("resource_consumption")
        if not rc:
            continue
        result = estimate_job_co2(rc, carbon_intensity_g_per_kwh, cpu_tdp_w, partition_config)
        total_co2_g += result["co2_g"]
        total_energy_kwh += result["energy_kwh"]
        jobs[run_id] = result

    return {
        "total_co2_g": round(total_co2_g, 4),
        "total_energy_kwh": round(total_energy_kwh, 6),
        "job_count": len(jobs),
        "jobs": jobs,
        "carbon_intensity_g_per_kwh": carbon_intensity_g_per_kwh,
    }


# ---------------------------------------------------------------------------
# Convenience: resolve intensity (live or static fallback)
# ---------------------------------------------------------------------------


def resolve_carbon_intensity(
    country_code: Optional[str] = None,
    api_key: Optional[str] = None,
) -> float:
    """Return carbon intensity (gCO2eq/kWh) for *country_code*.

    Tries ENTSO-E live query first (requires ``entsoe-py`` and *api_key*),
    then falls back to the static ``COUNTRY_DEFAULTS`` table, then to the
    EU average (300 gCO2eq/kWh).

    Args:
        country_code: ENTSO-E area code (e.g. ``"DK2"``, ``"FR"``).
        api_key: ENTSO-E API key.  If ``None`` the live query is skipped.

    Returns:
        Carbon intensity in gCO2eq/kWh.
    """
    if api_key and country_code:
        live = get_current_co2eq(api_key, country_code)
        if live is not None:
            return live

    return COUNTRY_DEFAULTS.get(country_code or "EU", COUNTRY_DEFAULTS["EU"])


# ---------------------------------------------------------------------------
# Partition power estimation
# ---------------------------------------------------------------------------

# Rough idle fraction of TDP when RAPL is unavailable (empirical average)
_IDLE_TDP_FRACTION: float = 0.35


def _read_rapl_energy_uj() -> Optional[float]:
    """Sum energy (µJ) across all Intel/AMD RAPL package domains.

    Reads ``/sys/class/powercap/intel-rapl/intel-rapl:N/energy_uj`` for every
    package found.  Returns ``None`` if the interface is absent or unreadable
    (e.g. no permission, non-x86 hardware).
    """
    rapl_root = "/sys/class/powercap/intel-rapl"
    if not os.path.isdir(rapl_root):
        return None
    total = 0.0
    found = False
    try:
        for entry in os.listdir(rapl_root):
            energy_file = os.path.join(rapl_root, entry, "energy_uj")
            if os.path.isfile(energy_file):
                with open(energy_file) as f:
                    total += float(f.read().strip())
                found = True
    except (OSError, ValueError):
        return None
    return total if found else None


def _cpu_tdp_from_proc() -> Optional[float]:
    """Estimate CPU TDP (W) by looking up the model name in ``/proc/cpuinfo``.

    Extracts the model name, parses the GHz suffix to guess generation, and
    returns a rough TDP.  This is intentionally imprecise — it is only used
    as a last-resort fallback when RAPL is unavailable.
    """
    try:
        with open("/proc/cpuinfo") as f:
            content = f.read()
    except OSError:
        return None

    # Count physical cores (unique physical id × core id pairs)
    # We just want a reasonable TDP for the package.
    match = re.search(r"model name\s*:\s*(.+)", content)
    if not match:
        return None
    model = match.group(1).lower()

    # Very rough heuristic by keyword
    if "xeon" in model or "epyc" in model or "threadripper" in model:
        return 150.0
    if "i9" in model or "ryzen 9" in model:
        return 95.0
    if "i7" in model or "ryzen 7" in model:
        return 65.0
    return 65.0  # safe default for i5 / Ryzen 5 class


def benchmark_partition_power(
    duration_s: float = 20.0,
) -> Dict[str, Any]:
    """Measure idle and loaded CPU power using the RAPL energy interface.

    Runs two phases back-to-back:
    1. **Idle** — sleep for *duration_s* seconds, measure energy delta.
    2. **Loaded** — saturate all CPU threads for *duration_s* seconds, measure
       energy delta.

    Falls back to TDP-based estimation when RAPL is unavailable (no
    ``/sys/class/powercap/intel-rapl`` or permission denied).

    Args:
        duration_s: Seconds for each measurement phase (default 20).

    Returns:
        Dict with keys:
        ``power_idle_w``, ``power_loaded_w``, ``method``
        (``"rapl"`` or ``"tdp_estimate"``), and ``cpu_model`` (if detected).
    """
    result: Dict[str, Any] = {}

    # Attempt to detect CPU model for informational purposes
    cpu_model = None
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    cpu_model = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    if cpu_model:
        result["cpu_model"] = cpu_model

    # -- Try RAPL --
    e0 = _read_rapl_energy_uj()
    if e0 is not None:
        # Idle phase
        t0 = time.monotonic()
        time.sleep(duration_s)
        t1 = time.monotonic()
        e1 = _read_rapl_energy_uj()

        idle_w: Optional[float] = None
        if e1 is not None and e1 >= e0:
            idle_w = (e1 - e0) / 1e6 / (t1 - t0)  # µJ → J → W

        # Loaded phase — one subprocess per core bypasses the GIL and
        # genuinely saturates the CPU package.
        busy_code = (
            "import time; end=time.monotonic()+"
            + repr(float(duration_s))
            + "\nwhile time.monotonic()<end: sum(i*i for i in range(10000))"
        )
        n = os.cpu_count() or 1
        e2 = _read_rapl_energy_uj()
        t2 = time.monotonic()
        procs = [
            subprocess.Popen([sys.executable, "-c", busy_code])
            for _ in range(n)
        ]
        for p in procs:
            p.wait()
        t3 = time.monotonic()
        e3 = _read_rapl_energy_uj()

        loaded_w: Optional[float] = None
        if e3 is not None and e2 is not None and e3 >= e2:
            loaded_w = (e3 - e2) / 1e6 / (t3 - t2)

        if idle_w is not None and loaded_w is not None:
            result["power_idle_w"] = round(idle_w, 1)
            result["power_loaded_w"] = round(loaded_w, 1)
            result["method"] = "rapl"
            result["duration_s"] = duration_s
            return result

    # -- Fallback: TDP estimate --
    tdp = _cpu_tdp_from_proc() or 65.0
    result["power_idle_w"] = round(tdp * _IDLE_TDP_FRACTION, 1)
    result["power_loaded_w"] = round(tdp, 1)
    result["method"] = "tdp_estimate"
    result["tdp_w"] = tdp
    return result
