"""CO2eq footprint estimation for pipeline steps and workflows.

Estimates CO2 emissions from resource consumption telemetry using a
simple CPU/GPU power model combined with an electricity carbon intensity
value (gCO2eq/kWh).

Carbon intensity is obtained from one or more configurable providers,
selected via the ``PYPE_CO2EQ_SRC`` config variable (comma-separated,
tried in order).  Supported providers:

- ``entsoe`` — ENTSO-E generation mix → CO2eq via ``ENTSOE_API_KEY``
  (requires ``entsoe-py``; area codes e.g. ``DK_2``, ``FR``, ``IT_NORD``).
- ``electricitymaps`` — Electricity Maps direct CO2eq via
  ``ELECTRICITY_MAPS_API_KEY`` (zone codes e.g. ``DK-DK2``, ``FR``).

When no live provider is available a static per-country average is used.

Public API
----------
get_current_co2eq(api_key, country_code) -> float | None
    Fetch live carbon intensity (gCO2eq/kWh) from ENTSO-E.

resolve_carbon_intensity(country_code, api_key, electricity_maps_api_key, providers) -> float
    Resolve intensity via configured providers with static fallback.

estimate_job_co2(resource_consumption, carbon_intensity_g_per_kwh, ...) -> dict
    Combine energy estimate with intensity to get gCO2eq for a single job.

estimate_workflow_co2(runtime, carbon_intensity_g_per_kwh, ...) -> dict
    Aggregate CO2 across all jobs in a pipeline_runtime dict.

CarbonCache
    SQLite-backed hourly intensity cache with multi-provider fallback chain.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import datetime as dt
from typing import Any, Dict, List, Optional

try:
    import pandas as pd
    from entsoe import EntsoeRawClient
    _ENTSOE_AVAILABLE = True
except ImportError:
    _ENTSOE_AVAILABLE = False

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
    "Biomass": 0,    # biogenic carbon — carbon-neutral per EU/IPCC grid accounting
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
    "DK-DK1": 160,
    "DK2": 200,
    "DK-DK2": 200,
    "ES": 202,
    "FI": 98,
    "FR": 85,
    "GR": 390,
    "HR": 193,
    "HU": 238,
    "GB": 238,
    "IE": 379,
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
    "TR": 339,
    "UK": 225,
    "EU": 300,  # rough EU-27 average
}

# Memory power: ~0.375 W per GB (DRAM TDP estimate)
_MEMORY_W_PER_GB: float = 0.375


def _country_default(region: Optional[str]) -> float:
    """Return static fallback intensity for *region*.

    Normalises common format variants before lookup:
    - Electricity Maps prefix: ``"DK-DK2"`` → ``"DK2"``
    - ENTSO-E underscore suffix: ``"DK_2"`` → ``"DK2"``
    """
    r = region or "EU"
    if r not in COUNTRY_DEFAULTS and "-" in r:
        r = r.split("-", 1)[1]   # DK-DK2 → DK2
    if r not in COUNTRY_DEFAULTS and "_" in r:
        r = r.replace("_", "")   # DK_2 → DK2, NO_2 → NO2, DE_LU → DELU (best effort)
    return COUNTRY_DEFAULTS.get(r, COUNTRY_DEFAULTS["EU"])


# ---------------------------------------------------------------------------
# ENTSO-E psrType code → EMISSION_FACTORS key
# ---------------------------------------------------------------------------

PSRTYPE_MAP: Dict[str, str] = {
    "B01": "Biomass",
    "B02": "Fossil Brown coal/Lignite",
    "B04": "Fossil Gas",
    "B05": "Fossil Hard coal",
    "B06": "Fossil Oil",
    "B09": "Other renewable",   # Geothermal
    "B11": "Hydro Run-of-river and poundage",
    "B12": "Hydro Water Reservoir",
    "B14": "Nuclear",
    "B15": "Other renewable",
    "B16": "Solar",
    "B17": "Waste",
    "B18": "Wind Offshore",
    "B19": "Wind Onshore",
    "B20": "Other",
}


# ENTSO-E GL_MarketDocument XML namespace
_ENTSOE_NS = {"gl": "urn:iec62325.351:tc57wg16:451-6:generationloaddocument:3:0"}


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------


def _http_get_json(url: str, headers: Dict[str, str], timeout: int = 5) -> Any:
    """GET *url* with *headers*, parse response as JSON and return the result.

    Raises on any network or HTTP error (caller decides how to handle).
    """
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# ---------------------------------------------------------------------------
# ENTSO-E live query
# ---------------------------------------------------------------------------


def _parse_generation_xml(xml_str: str) -> Dict[str, float]:
    """Parse a GL_MarketDocument XML string into {fuel_name: latest_mw}.

    Each TimeSeries element carries one fuel type (psrType code) and one or
    more Period/Point entries.  We take the last Point of the last Period,
    which corresponds to the most recently completed interval.
    """
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return {}

    generation: Dict[str, float] = {}
    for ts in root.findall("gl:TimeSeries", _ENTSOE_NS):
        psr_el = ts.find("gl:MktPSRType/gl:psrType", _ENTSOE_NS)
        if psr_el is None:
            continue
        fuel = PSRTYPE_MAP.get(psr_el.text.strip() if psr_el.text else "")
        if not fuel:
            continue
        periods = ts.findall("gl:Period", _ENTSOE_NS)
        if not periods:
            continue
        points = periods[-1].findall("gl:Point", _ENTSOE_NS)
        if not points:
            continue
        qty_el = points[-1].find("gl:quantity", _ENTSOE_NS)
        if qty_el is None or not qty_el.text:
            continue
        try:
            generation[fuel] = generation.get(fuel, 0.0) + float(qty_el.text)
        except ValueError:
            continue
    return generation


def _parse_resolution_minutes(resolution: str) -> int:
    """Parse ISO 8601 duration string (PT60M, PT15M, PT1H) to minutes."""
    m = re.match(r"PT(\d+)([MH])", (resolution or "").upper())
    if not m:
        return 60
    value, unit = int(m.group(1)), m.group(2)
    return value if unit == "M" else value * 60


def _parse_forecast_xml(xml_str: str) -> Dict[dt.datetime, Dict[str, float]]:
    """Parse a GL_MarketDocument forecast XML into {utc_datetime: {fuel: mw}}.

    Iterates over all TimeSeries/Period/Point entries, reconstructing the
    absolute UTC timestamp for each slot from the period start time and the
    point position index.
    """
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return {}

    slots: Dict[dt.datetime, Dict[str, float]] = {}

    for ts in root.findall("gl:TimeSeries", _ENTSOE_NS):
        psr_el = ts.find("gl:MktPSRType/gl:psrType", _ENTSOE_NS)
        if psr_el is None:
            continue
        fuel = PSRTYPE_MAP.get(psr_el.text.strip() if psr_el.text else "")
        if not fuel:
            continue

        for period in ts.findall("gl:Period", _ENTSOE_NS):
            start_el = period.find("gl:timeInterval/gl:start", _ENTSOE_NS)
            res_el = period.find("gl:resolution", _ENTSOE_NS)
            if start_el is None or not start_el.text:
                continue
            try:
                period_start = dt.datetime.fromisoformat(
                    start_el.text.replace("Z", "+00:00")
                )
            except ValueError:
                continue

            res_min = _parse_resolution_minutes(res_el.text if res_el is not None else "PT60M")

            for point in period.findall("gl:Point", _ENTSOE_NS):
                pos_el = point.find("gl:position", _ENTSOE_NS)
                qty_el = point.find("gl:quantity", _ENTSOE_NS)
                if pos_el is None or qty_el is None:
                    continue
                try:
                    slot_ts = period_start + dt.timedelta(minutes=res_min * (int(pos_el.text) - 1))
                    mw = float(qty_el.text)
                except (ValueError, TypeError):
                    continue
                slot = slots.setdefault(slot_ts, {})
                slot[fuel] = slot.get(fuel, 0.0) + mw

    return slots


def forecast_carbon_intensity(
    api_key: str,
    country_code: str = "EU",
    hours_ahead: int = 24,
) -> List[Dict[str, Any]]:
    """Return an hourly carbon intensity forecast for the next *hours_ahead* hours.

    Strategy:
    1. Fetch current actual generation mix (3h lookback) to establish the
       non-renewable baseline (biomass, fossil, waste, etc.).
    2. Fetch the wind+solar forecast for the next *hours_ahead* hours.
    3. For each forecast slot, substitute the forecast renewables into the
       baseline mix, recompute total MW and weighted CO2 intensity.

    The assumption is that dispatchable generation stays roughly flat in the
    near term — what varies is wind and solar. This gives a much better
    estimate than a static country default.

    Falls back to ``query_generation_forecast`` (total, no fuel breakdown) if
    wind/solar forecast is unavailable; in that case returns an empty list
    since fuel composition cannot be determined.

    Args:
        api_key: ENTSO-E API key.
        country_code: ENTSO-E area code (e.g. ``"DK_2"``, ``"FR"``).
        hours_ahead: How many hours of forecast to fetch (default 24).

    Returns:
        List of ``{"timestamp", "co2_g_per_kwh", "total_mw"}`` dicts sorted
        by timestamp, or an empty list on any failure.
    """
    if not _ENTSOE_AVAILABLE:
        return []

    try:
        client = EntsoeRawClient(api_key=api_key)
        now = pd.Timestamp.now(tz="UTC")

        # 1. Current actual generation mix — non-renewable baseline
        actual_xml = client.query_generation(
            country_code, start=now - pd.Timedelta(hours=3), end=now
        )
        actual_mix = _parse_generation_xml(actual_xml)
        # Keep only non-renewable fuels as the dispatchable baseline
        _renewable = {"Wind Offshore", "Wind Onshore", "Solar"}
        non_renewable = {f: mw for f, mw in actual_mix.items() if f not in _renewable}

        # 2. Wind + solar forecast
        forecast_xml = client.query_wind_and_solar_forecast(
            country_code, start=now, end=now + pd.Timedelta(hours=hours_ahead)
        )
        renewable_slots = _parse_forecast_xml(forecast_xml)

        if not renewable_slots:
            return []

        # 3. Combine per slot
        result = []
        for slot_ts in sorted(renewable_slots):
            gen = dict(non_renewable)
            gen.update(renewable_slots[slot_ts])  # substitute forecast renewables
            total_mw = sum(gen.values())
            if total_mw == 0:
                continue
            co2 = sum(
                (mw / total_mw) * EMISSION_FACTORS.get(fuel, EMISSION_FACTORS["Other"])
                for fuel, mw in gen.items()
            )
            result.append({
                "timestamp": slot_ts,
                "co2_g_per_kwh": round(co2, 1),
                "total_mw": round(total_mw, 1),
            })
        return result
    except Exception:
        return []


def find_green_window(
    forecast: List[Dict[str, Any]],
    duration_hours: float = 1.0,
    deadline: Optional[dt.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Find the lowest-carbon contiguous window in a forecast.

    Given the output of ``forecast_carbon_intensity``, returns the start slot
    whose *duration_hours*-wide window has the lowest mean intensity, optionally
    constrained to finish before *deadline*.

    Args:
        forecast: Sorted list of hourly slots from ``forecast_carbon_intensity``.
        duration_hours: Required window width in hours (default 1).
        deadline: Latest acceptable finish time.  ``None`` means no constraint.

    Returns:
        Dict with ``timestamp`` (window start), ``co2_g_per_kwh`` (mean intensity
        over the window), and ``slots`` (list of constituent slot dicts).
        Returns ``None`` if no suitable window exists.
    """
    if not forecast:
        return None

    n_slots = max(1, round(duration_hours))  # forecast is hourly
    best: Optional[Dict[str, Any]] = None

    for i in range(len(forecast) - n_slots + 1):
        window = forecast[i: i + n_slots]
        if deadline is not None and window[-1]["timestamp"] > deadline:
            break
        mean_co2 = sum(s["co2_g_per_kwh"] for s in window) / len(window)
        if best is None or mean_co2 < best["co2_g_per_kwh"]:
            best = {
                "timestamp": window[0]["timestamp"],
                "co2_g_per_kwh": round(mean_co2, 1),
                "slots": window,
            }

    return best


def get_current_co2eq(api_key: str, country_code: str = "EU") -> Optional[float]:
    """Return the current carbon intensity (gCO2eq/kWh) for *country_code*.

    Tries the forecast first slot (more accurate — current hour estimate based
    on today's wind/solar forecast + dispatchable baseline), then falls back to
    the 3h-delayed actual generation mix if the forecast is unavailable.

    Requires the ``entsoe-py`` package and a valid ENTSO-E API key (free
    registration at transparency.entsoe.eu).

    Returns ``None`` if entsoe-py is not installed or both data sources fail.
    """
    if not _ENTSOE_AVAILABLE:
        return None

    # Primary: forecast first slot (current hour)
    try:
        slots = forecast_carbon_intensity(api_key, country_code, hours_ahead=2)
        if slots:
            return slots[0]["co2_g_per_kwh"]
    except Exception:
        pass

    # Fallback: 3h-delayed actual generation mix
    try:
        client = EntsoeRawClient(api_key=api_key)
        now = pd.Timestamp.now(tz="UTC")
        xml_str = client.query_generation(country_code, start=now - pd.Timedelta(hours=3), end=now)
        generation = _parse_generation_xml(xml_str)
        total_mw = sum(generation.values())
        if total_mw > 0:
            return round(sum(
                (mw / total_mw) * EMISSION_FACTORS.get(fuel, EMISSION_FACTORS["Other"])
                for fuel, mw in generation.items()
            ), 1)
    except Exception:
        pass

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


def estimate_job_co2_from_samples(
    resource_samples: List[Dict[str, Any]],
    cache: Optional["CarbonCache"] = None,
    region: Optional[str] = None,
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Timeline-matched CO2 estimate using per-sample carbon intensity.

    Prefers the ``co2_g_per_kwh`` field embedded in each sample by
    ``ResourceMonitor`` (written at collection time — most accurate).  Falls
    back to a ``CarbonCache`` lookup when the field is absent (e.g. older
    sample files), and finally to the static ``COUNTRY_DEFAULTS`` table.

    For each consecutive pair of samples the energy drawn over that interval
    is multiplied by the intensity recorded at the start of the interval,
    giving a per-interval CO2 contribution that is summed across the job.

    Args:
        resource_samples: List of sample dicts from ``resource_samples.json``.
            Expected keys: ``elapsed_seconds``, ``cpu_percent``,
            ``memory_rss_mb``; optional ``co2_g_per_kwh``, ``timestamp``.
        cache: Optional ``CarbonCache`` used as fallback when ``co2_g_per_kwh``
            is absent from a sample.  If ``None`` and samples lack the field,
            ``COUNTRY_DEFAULTS`` is used.
        region: Zone/area code for the cache/defaults fallback.
        cpu_tdp_w: CPU package TDP fallback when no partition config given.
        partition_config: Optional dict with ``power_idle_w`` / ``power_loaded_w``.

    Returns:
        Dict with ``co2_g``, ``energy_kwh``, ``carbon_intensity_g_per_kwh``
        (intensity averaged over the job), ``power_w_avg``, ``duration_seconds``,
        and ``method`` (``"timeline"``).  Empty dict if fewer than 2 samples.
    """
    if len(resource_samples) < 2:
        return {}

    fallback_intensity = _country_default(region)

    total_co2_g = 0.0
    total_energy_kwh = 0.0
    total_power_w_sum = 0.0
    total_intensity_sum = 0.0
    n_intervals = 0

    for i in range(len(resource_samples) - 1):
        s0 = resource_samples[i]
        s1 = resource_samples[i + 1]

        dt_s = s1.get("elapsed_seconds", 0.0) - s0.get("elapsed_seconds", 0.0)
        if dt_s <= 0:
            continue

        sample_rc = {
            "cpu_percent_avg": s0.get("cpu_percent", 0.0),
            "memory_rss_mb_avg": s0.get("memory_rss_mb", 0.0),
            "gpu_power_w_avg": sum(
                d.get("power_w", 0.0) for d in s0.get("gpu_devices", [])
            ),
        }
        power_w = estimate_power_w(sample_rc, cpu_tdp_w, partition_config)
        energy_kwh = (power_w * dt_s) / 3_600_000.0

        # Prefer embedded intensity, then cache, then static default
        if "co2_g_per_kwh" in s0:
            intensity = s0["co2_g_per_kwh"]
        elif cache is not None and region and "timestamp" in s0:
            ts = dt.datetime.fromtimestamp(s0["timestamp"], tz=dt.timezone.utc)
            intensity = cache.get(region, ts) or fallback_intensity
        else:
            intensity = fallback_intensity

        total_co2_g += energy_kwh * intensity
        total_energy_kwh += energy_kwh
        total_power_w_sum += power_w
        total_intensity_sum += intensity
        n_intervals += 1

    duration_s = (
        resource_samples[-1].get("elapsed_seconds", 0.0)
        - resource_samples[0].get("elapsed_seconds", 0.0)
    )

    avg_intensity = round(total_intensity_sum / n_intervals, 1) if n_intervals else 0.0
    avg_power_w = round(total_power_w_sum / n_intervals, 2) if n_intervals else 0.0

    return {
        "co2_g": round(total_co2_g, 4),
        "energy_kwh": round(total_energy_kwh, 6),
        "carbon_intensity_g_per_kwh": avg_intensity,
        "power_w_avg": avg_power_w,
        "duration_seconds": round(duration_s, 2),
        "method": "timeline",
    }


def pipeline_cpu_curve(
    pipeline_runtime: Dict[str, Any],
    n_bins: int = 100,
) -> List[Dict[str, Any]]:
    """Produce a low-resolution CPU utilisation curve over the pipeline lifetime.

    Aligns all jobs' resource_timeline points by wall-clock timestamp and bins
    total CPU% across concurrent jobs into ``n_bins`` equally-spaced windows.

    Args:
        pipeline_runtime: Loaded pipeline_runtime.yaml dict.
        n_bins: Number of time buckets (default 100).

    Returns:
        List of ``{t, cpu_pct}`` dicts ordered by time.
        ``t`` is an ISO timestamp at the midpoint of each bin.
        ``cpu_pct`` is the average total CPU across all jobs active in that bin.
        Empty bins (no jobs active) have ``cpu_pct=0.0``.
    """
    points = []  # (unix_ts, cpu_pct)
    for key, job in pipeline_runtime.items():
        if key.startswith("__") or not isinstance(job, dict):
            continue
        for pt in job.get("resource_timeline", []):
            try:
                ts = dt.datetime.fromisoformat(pt["t"]).timestamp()
                cpu = float(pt["cpu"])
                if cpu >= 0:
                    points.append((ts, cpu))
            except (KeyError, ValueError, TypeError):
                continue

    if not points:
        return []

    t_start = min(p[0] for p in points)
    t_end = max(p[0] for p in points)
    duration = t_end - t_start
    if duration <= 0:
        return [{"t": dt.datetime.fromtimestamp(t_start).isoformat(), "cpu_pct": sum(p[1] for p in points)}]

    bin_size = duration / n_bins
    cpu_sum = [0.0] * n_bins
    count = [0] * n_bins

    for ts, cpu in points:
        idx = min(int((ts - t_start) / bin_size), n_bins - 1)
        cpu_sum[idx] += cpu
        count[idx] += 1

    result = []
    for i in range(n_bins):
        mid_ts = t_start + (i + 0.5) * bin_size
        result.append({
            "t": dt.datetime.fromtimestamp(mid_ts).isoformat(),
            "cpu_pct": round(cpu_sum[i] / count[i], 1) if count[i] > 0 else 0.0,
        })
    return result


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
    electricity_maps_api_key: Optional[str] = None,
    providers: Optional[str] = None,
) -> float:
    """Return carbon intensity (gCO2eq/kWh) for *country_code*.

    Tries live providers in the order given by *providers* (comma-separated,
    default ``"entsoe"``), then falls back to the static ``COUNTRY_DEFAULTS``
    table and finally the EU average (300 gCO2eq/kWh).

    Args:
        country_code: Area/zone code.  Format depends on provider:
            ``"DK2"`` for ENTSO-E, ``"DK-DK2"`` for Electricity Maps.
        api_key: ENTSO-E API key.
        electricity_maps_api_key: Electricity Maps API key.
        providers: Comma-separated provider list (e.g. ``"electricitymaps"``).
            Defaults to ``"entsoe"``.

    Returns:
        Carbon intensity in gCO2eq/kWh.
    """
    provider_list = [p.strip() for p in (providers or "entsoe").split(",") if p.strip()]
    for provider in provider_list:
        if provider == "entsoe" and api_key and country_code:
            live = get_current_co2eq(api_key, country_code)
            if live is not None:
                return live
        elif provider == "electricitymaps" and electricity_maps_api_key and country_code:
            result = _fetch_electricity_maps_intensity(electricity_maps_api_key, country_code)
            if result is not None:
                return result[0]

    return _country_default(country_code)


# ---------------------------------------------------------------------------
# Intensity cache (SQLite)
# ---------------------------------------------------------------------------

def _fetch_compute_bio_intensity(
    base_url: str,
    token: str,
    region: str,
) -> Optional[tuple]:
    """Fetch carbon intensity (and optional forecast) from the compute.bio API.

    Expected response shape::

        {
          "co2_g_per_kwh": 95.3,
          "forecast": [                          # optional
            {"timestamp": "2026-04-05T14:00Z", "co2_g_per_kwh": 95.3, "total_mw": 42300},
            ...
          ]
        }

    Returns ``(current_intensity, forecast_list)`` on success, ``None`` on any
    error.  ``forecast_list`` may be empty if the API does not include it.
    """
    url = f"{base_url.rstrip('/')}/carbon/intensity/{region}"
    try:
        data = _http_get_json(url, {"Authorization": f"Bearer {token}", "Accept": "application/json"})
    except Exception:
        return None

    value = data.get("co2_g_per_kwh")
    if value is None:
        return None

    # Normalise forecast slots to the same shape as forecast_carbon_intensity()
    forecast = []
    for slot in data.get("forecast", []):
        try:
            ts = dt.datetime.fromisoformat(slot["timestamp"].replace("Z", "+00:00"))
            forecast.append({
                "timestamp": ts,
                "co2_g_per_kwh": float(slot["co2_g_per_kwh"]),
                "total_mw": float(slot.get("total_mw", 0)),
            })
        except (KeyError, ValueError):
            continue

    return float(value), forecast


def _fetch_electricity_maps_intensity(
    api_key: str,
    zone: str,
) -> Optional[tuple]:
    """Fetch carbon intensity (and forecast) from the Electricity Maps API.

    Returns CO2eq directly — no energy-mix calculation needed.

    Note on zone naming: Electricity Maps uses IETF-style codes (e.g. ``DK-DK2``,
    ``FR``, ``DE``) which differ from ENTSO-E area codes (``DK2``, ``FR``, ``DE``).
    Set ``PYPE_CARBON_COUNTRY`` to the correct format for the active provider.

    Expected response shapes::

        # /v3/carbon-intensity/latest
        {"zone": "DK-DK2", "carbonIntensity": 150, "datetime": "2026-04-05T14:00Z", ...}

        # /v3/carbon-intensity/forecast
        {"zone": "DK-DK2", "forecast": [{"datetime": "...", "carbonIntensity": 150}, ...]}

    Returns ``(current_intensity, forecast_list)`` on success, ``None`` on any error.
    ``forecast_list`` may be empty if the forecast endpoint fails.
    """
    base = "https://api.electricitymap.org/v3"
    headers = {"auth-token": api_key, "Accept": "application/json"}

    try:
        data = _http_get_json(f"{base}/carbon-intensity/latest?zone={zone}", headers)
    except urllib.error.HTTPError as e:
        sys.stderr.write(f"[carbon] electricitymaps API error: HTTP {e.code} for zone={zone}\n")
        return None
    except Exception as e:
        sys.stderr.write(f"[carbon] electricitymaps request failed: {type(e).__name__}: {e}\n")
        return None

    value = data.get("carbonIntensity")
    if value is None:
        return None

    forecast = []
    try:
        fdata = _http_get_json(f"{base}/carbon-intensity/forecast?zone={zone}", headers)
        for slot in fdata.get("forecast", []):
            try:
                ts = dt.datetime.fromisoformat(slot["datetime"].replace("Z", "+00:00"))
                forecast.append({
                    "timestamp": ts,
                    "co2_g_per_kwh": float(slot["carbonIntensity"]),
                    "total_mw": 0.0,
                })
            except (KeyError, ValueError):
                continue
    except Exception:
        pass

    return float(value), forecast


_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS carbon_intensity (
    timestamp     TEXT NOT NULL,
    region        TEXT NOT NULL,
    co2_g_per_kwh REAL NOT NULL,
    source        TEXT NOT NULL DEFAULT 'entsoe',
    PRIMARY KEY (timestamp, region)
)
"""


class CarbonCache:
    """SQLite-backed hourly carbon intensity cache.

    Safe for concurrent use by multiple workers:

    - **WAL journal mode** — readers never block writers; separate-region
      writes proceed in parallel without contention.
    - **connect(timeout=10)** — instead of immediately raising
      ``OperationalError: database is locked``, SQLite retries for up to
      10 seconds, covering the milliseconds a write lock is ever held.
    - **INSERT OR IGNORE** — if two workers race to insert the same
      ``(timestamp, region)`` row (the only real conflict scenario), the
      second write is silently discarded.  The value is identical anyway
      since both fetched the same ENTSO-E hour.

    The table stays small: one row per hour per active region; old rows are
    never purged because they are needed for post-hoc CO2 accounting.
    """

    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db_path = db_path
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(_CACHE_SCHEMA)

    @staticmethod
    def _hour_key(ts: dt.datetime) -> str:
        """Normalise a datetime to an hourly ISO8601 UTC string."""
        utc = ts.astimezone(dt.timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        return utc.strftime("%Y-%m-%dT%H:00+00:00")

    def get(self, region: str, hour: dt.datetime) -> Optional[float]:
        """Return cached intensity for *region* at *hour*, or ``None``."""
        key = self._hour_key(hour)
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT co2_g_per_kwh FROM carbon_intensity WHERE timestamp=? AND region=?",
                    (key, region),
                ).fetchone()
            return row[0] if row else None
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            return None

    def put(
        self,
        region: str,
        hour: dt.datetime,
        co2_g_per_kwh: float,
        source: str = "entsoe",
    ) -> None:
        """Insert *co2_g_per_kwh* for *region* at *hour*.  No-op if row exists."""
        key = self._hour_key(hour)
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO carbon_intensity VALUES (?, ?, ?, ?)",
                    (key, region, co2_g_per_kwh, source),
                )
        except sqlite3.OperationalError:
            pass  # lock timeout — another worker already wrote it

    def put_forecast(self, region: str, forecast: List[Dict[str, Any]], source: str = "entsoe_forecast") -> None:
        """Bulk-insert all slots from a forecast list.

        Fetching and caching a full 24h forecast in one call means subsequent
        workers skip the API entirely for the rest of the day.
        """
        rows = [
            (self._hour_key(s["timestamp"]), region, s["co2_g_per_kwh"], source)
            for s in forecast
        ]
        try:
            with self._connect() as conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO carbon_intensity VALUES (?, ?, ?, ?)",
                    rows,
                )
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            pass

    def get_or_fetch(
        self,
        region: str,
        compute_bio_url: Optional[str] = None,
        compute_bio_token: Optional[str] = None,
        entsoe_api_key: Optional[str] = None,
        electricity_maps_api_key: Optional[str] = None,
        providers: Optional[str] = None,
    ) -> float:
        """Return intensity for the current hour using a fallback chain.

        1. **Local cache** — single SQLite read; free and instant.
        2. **compute.bio API** — one HTTP call per installation per hour per
           region; also caches any forecast slots returned so the rest of the
           day is free for all workers.
        3. **Live providers** — iterated in the order given by *providers*
           (comma-separated, default ``"entsoe"``).  Supported values:

           - ``"entsoe"`` — ENTSO-E day-ahead generation mix → CO2eq.
             Requires *entsoe_api_key* and ENTSO-E area code (e.g. ``DK2``).
           - ``"electricitymaps"`` — Electricity Maps direct CO2eq.
             Requires *electricity_maps_api_key* and EM zone code (e.g. ``DK-DK2``).

           First provider that returns a result wins; the rest are skipped.
        4. **Static country average** — always succeeds; cached so even this
           lookup is paid only once per hour.

        The first worker that misses the cache pays the fetch cost; every
        subsequent worker that hour just hits the SQLite row.
        """
        now = dt.datetime.now(dt.timezone.utc)

        # 1. Cache hit
        cached = self.get(region, now)
        if cached is not None:
            return cached

        # 2. compute.bio API
        if compute_bio_url and compute_bio_token:
            result = _fetch_compute_bio_intensity(compute_bio_url, compute_bio_token, region)
            if result is not None:
                value, forecast = result
                if forecast:
                    self.put_forecast(region, forecast)
                else:
                    self.put(region, now, value, source="compute_bio")
                cached = self.get(region, now)
                if cached is not None:
                    return cached

        # 3. Live providers (in configured order)
        provider_list = [p.strip() for p in (providers or "entsoe").split(",") if p.strip()]
        for provider in provider_list:
            if provider == "entsoe" and entsoe_api_key:
                forecast = forecast_carbon_intensity(entsoe_api_key, region, hours_ahead=24)
                if forecast:
                    self.put_forecast(region, forecast, source="entsoe_forecast")
                    cached = self.get(region, now)
                    if cached is not None:
                        return cached
            elif provider == "electricitymaps" and electricity_maps_api_key:
                result = _fetch_electricity_maps_intensity(electricity_maps_api_key, region)
                if result is not None:
                    value, forecast = result
                    if forecast:
                        self.put_forecast(region, forecast, source="electricitymaps_forecast")
                    else:
                        self.put(region, now, value, source="electricitymaps")
                    cached = self.get(region, now)
                    if cached is not None:
                        return cached

        # 4. Static fallback — not cached in SQLite so the API is retried next hour
        return _country_default(region)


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
