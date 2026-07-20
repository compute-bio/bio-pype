"""CO2eq footprint estimation for pipeline steps and workflows.

Estimates CO2 emissions from resource consumption telemetry using a simple
CPU/GPU power model combined with an electricity carbon intensity value
(gCO2eq/kWh).

Carbon intensity fetching is delegated to the ``carbon_intensity`` package
(pypi: ``bio-pype-carbon-intensity``), using its single-zone worker fast
path — for ENTSO-E zones that is the quick production-only estimate, not
the flow-traced consumption solve.  The provider is selected by
``PYPE_CO2EQ_SRC``:

- ``entsoe``          — ENTSO-E generation mix via ``ENTSOE_API_KEY``
- ``uk``              — carbonintensity.org.uk, ``GB`` + DNO regions (no key)
- ``au``              — OpenElectricity/AEMO via ``OPENELECTRICITY_API_KEY``
- ``electricitymaps`` — Electricity Maps direct CO2eq via ``ELECTRICITY_MAPS_API_KEY``
- ``compute_bio``     — compute.bio API via ``COMPUTE_BIO_TOKEN`` / ``COMPUTE_BIO_API_URL``
- unset               — auto-route by zone (``FR`` → entsoe, ``GB-LONDON`` → uk,
  ``AU-NSW1`` → au, unknown zones → electricitymaps)

Public API
----------
fetch_intensity(region, provider, ...) -> (float, list) | None
    Fetch current intensity from the configured provider.

CarbonCache
    SQLite-backed hourly cache with a fetch-lock that limits API calls to
    one per hour across all concurrent processes.

estimate_job_co2(resource_consumption, carbon_intensity_g_per_kwh, ...) -> dict
estimate_job_co2_from_samples(resource_samples, fallback_intensity, ...) -> dict
estimate_workflow_co2(runtime, carbon_intensity_g_per_kwh, ...) -> dict
benchmark_partition_power(duration_s) -> dict
find_green_window(forecast, duration_hours, deadline) -> dict | None
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import carbon_intensity
from carbon_intensity import IntensityRecord, ProviderConfig, resolve_zone

# ---------------------------------------------------------------------------
# Constants — all tuneable numbers in one place
# ---------------------------------------------------------------------------

_DB_TIMEOUT_S: int = 10  # SQLite busy-wait timeout (seconds)
_HTTP_TIMEOUT_S: int = 5  # HTTP request timeout (seconds)
_FORECAST_HOURS: int = 24  # hours of ENTSO-E forecast fetched per call
_LOCK_TTL_S: int = 300  # fetch-lock TTL; stale after this many seconds
_FETCH_RETRIES: int = 3  # API attempts before giving up for the hour
_FETCH_RETRY_DELAY_S: float = 1.0  # seconds between retry attempts
_MEMORY_W_PER_GB: float = 0.375  # DRAM power estimate (W per GB)
_IDLE_TDP_FRACTION: float = 0.35  # idle power as fraction of TDP (RAPL fallback)

# Providers whose zone codes live in carbon_intensity's own namespace and can
# be alias-normalised (``DE`` -> ``DE_LU``, ``UK`` -> ``GB``).  Electricity
# Maps and compute.bio zones pass through verbatim — their codes overlap ours
# with different meanings (e.g. ``DE``, ``DK-DK1``).
_OWN_NAMESPACE_PROVIDERS = {"entsoe", "uk", "au"}


def find_green_window(
    forecast: List[Dict[str, Any]],
    duration_hours: float = 1.0,
    deadline: Optional[dt.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Return the lowest-carbon contiguous window in *forecast*.

    Args:
        forecast: Sorted list of hourly slots as returned by ``fetch_intensity``.
        duration_hours: Required window width in hours.
        deadline: Latest acceptable finish time; ``None`` means no constraint.

    Returns:
        Dict with ``timestamp``, ``co2_g_per_kwh`` (mean), and ``slots``,
        or ``None`` if no suitable window exists.
    """
    if not forecast:
        return None
    n_slots = max(1, round(duration_hours))
    best: Optional[Dict[str, Any]] = None
    for i in range(len(forecast) - n_slots + 1):
        window = forecast[i : i + n_slots]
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


# ---------------------------------------------------------------------------
# Intensity fetching — thin adapter over the carbon_intensity package
# ---------------------------------------------------------------------------


def _provider_config(
    entsoe_api_key: Optional[str] = None,
    electricity_maps_api_key: Optional[str] = None,
) -> ProviderConfig:
    """Build a ProviderConfig from pype's configuration.

    Explicitly passed keys win; the rest come from ``pype.__config__`` so the
    pype config-file/env mechanism stays the source of truth (imported lazily
    to keep this module importable without a full pype config).
    """
    from pype.__config__ import (
        COMPUTE_BIO_API_URL,
        COMPUTE_BIO_TOKEN,
        ELECTRICITY_MAPS_API_KEY,
        ENTSOE_API_KEY,
        OPENELECTRICITY_API_KEY,
    )

    return ProviderConfig(
        entsoe_api_key=entsoe_api_key or ENTSOE_API_KEY or "",
        electricity_maps_api_key=electricity_maps_api_key
        or ELECTRICITY_MAPS_API_KEY
        or "",
        openelectricity_api_key=OPENELECTRICITY_API_KEY or "",
        compute_bio_api_url=COMPUTE_BIO_API_URL or "",
        compute_bio_token=COMPUTE_BIO_TOKEN or "",
        http_timeout_s=_HTTP_TIMEOUT_S,
    )


def _records_to_slots(records: List[IntensityRecord]) -> List[Dict[str, Any]]:
    """Convert IntensityRecords to the legacy forecast slot dicts used by
    ``CarbonCache.put_forecast`` and ``find_green_window``."""
    return [
        {
            "timestamp": r.start,
            "co2_g_per_kwh": round(r.intensity_g_per_kwh, 1),
            "total_mw": round(sum(r.generation_mix.values()), 1)
            if r.mix_unit == "MW"
            else 0.0,
        }
        for r in records
    ]


def fetch_intensity(
    region: str,
    provider: Optional[str] = None,
    entsoe_api_key: Optional[str] = None,
    electricity_maps_api_key: Optional[str] = None,
) -> Optional[Tuple[float, List[Dict[str, Any]]]]:
    """Fetch current carbon intensity from the configured provider.

    ``provider`` empty/None means auto-route by zone via the carbon_intensity
    registry.  Returns ``(current_g_per_kwh, forecast_slots)`` on success,
    ``None`` on any failure.  ``forecast_slots`` may be empty.  No fallback
    chain — if the configured provider fails, the caller decides what to do.
    """
    config = _provider_config(entsoe_api_key, electricity_maps_api_key)
    provider = provider or None
    if provider in _OWN_NAMESPACE_PROVIDERS:
        region = resolve_zone(region)
    try:
        record = carbon_intensity.get_current(region, config, provider=provider)
    except Exception as e:
        sys.stderr.write(
            f"[carbon] {provider or 'auto'} zone={region} "
            f"{type(e).__name__}: {e}\n"
        )
        return None
    if record is None:
        return None

    try:
        forecast = _records_to_slots(
            carbon_intensity.get_forecast(region, config, provider=provider)
        )
    except Exception:
        forecast = []

    return float(record.intensity_g_per_kwh), forecast


# ---------------------------------------------------------------------------
# SQLite cache
# ---------------------------------------------------------------------------

_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS carbon_intensity (
    timestamp     TEXT NOT NULL,
    region        TEXT NOT NULL,
    co2_g_per_kwh REAL NOT NULL,
    source        TEXT NOT NULL DEFAULT 'unknown',
    PRIMARY KEY (timestamp, region)
);
CREATE TABLE IF NOT EXISTS carbon_fetch_lock (
    hour_key  TEXT PRIMARY KEY,
    locked_at REAL NOT NULL
);
"""


class CarbonCache:
    """SQLite-backed hourly carbon intensity cache.

    - WAL journal mode: readers never block writers.
    - ``carbon_fetch_lock`` table: only one process calls the API per hour,
      others wait 2 s then read from the DB.
    - In-memory hour cache (``_mem_hour`` / ``_mem_value``): calling
      ``get_current()`` at 1-second intervals costs no IO within the same hour.
    """

    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db_path = db_path
        self._mem_hour: Optional[str] = None
        self._mem_value: Optional[float] = None
        try:
            self._init_db()
        except Exception:
            pass  # non-fatal; get/put already handle failures gracefully

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=_DB_TIMEOUT_S)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_CACHE_SCHEMA)

    @staticmethod
    def _hour_key(ts: dt.datetime) -> str:
        utc = ts.astimezone(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
        return utc.strftime("%Y-%m-%dT%H:00+00:00")

    # -- read / write --------------------------------------------------------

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
        source: str = "unknown",
    ) -> None:
        """Insert *co2_g_per_kwh* for *region* at *hour*.  No-op if row exists."""
        key = self._hour_key(hour)
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO carbon_intensity VALUES (?, ?, ?, ?)",
                    (key, region, co2_g_per_kwh, source),
                )
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            pass

    def put_forecast(
        self,
        region: str,
        forecast: List[Dict[str, Any]],
        source: str = "forecast",
    ) -> None:
        """Bulk-insert forecast slots — one row per hour per region."""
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

    # -- fetch-lock ----------------------------------------------------------

    def _try_lock(self, hour_key: str) -> bool:
        """Try to acquire the fetch-lock for *hour_key*.

        Clears stale locks (older than ``_LOCK_TTL_S``) before attempting.
        Returns ``True`` if this caller should proceed with the API fetch.
        """
        stale_cutoff = time.time() - _LOCK_TTL_S
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM carbon_fetch_lock WHERE hour_key=? AND locked_at<?",
                    (hour_key, stale_cutoff),
                )
                conn.execute(
                    "INSERT INTO carbon_fetch_lock VALUES (?, ?)",
                    (hour_key, time.time()),
                )
            return True
        except (
            sqlite3.IntegrityError,
            sqlite3.OperationalError,
            sqlite3.DatabaseError,
        ):
            return False

    # -- high-level API ------------------------------------------------------

    def refresh(
        self,
        region: str,
        provider: Optional[str] = None,
        entsoe_api_key: Optional[str] = None,
        electricity_maps_api_key: Optional[str] = None,
    ) -> Optional[float]:
        """Populate the cache for the current hour if not already present.

        1. Cache hit → return immediately (no network).
        2. No provider configured → auto-route by zone (carbon_intensity
           registry).
        3. Acquire fetch-lock (one writer per hour):
           - Lock not acquired: sleep 2 s, re-read DB, return whatever is there.
           - Lock acquired: retry up to ``_FETCH_RETRIES`` times with
             ``_FETCH_RETRY_DELAY_S`` between attempts.
        4. On success: write to DB (and bulk-insert forecast if available),
           return value.
        5. All retries exhausted: return ``None``.  The lock stays for
           ``_LOCK_TTL_S`` seconds preventing other workers from hammering the
           API; it expires automatically so the next worker can retry.
        """
        now = dt.datetime.now(dt.timezone.utc)

        cached = self.get(region, now)
        if cached is not None:
            return cached

        hour_key = self._hour_key(now)
        if not self._try_lock(hour_key):
            time.sleep(2)
            return self.get(region, now)

        for attempt in range(_FETCH_RETRIES):
            try:
                result = fetch_intensity(
                    region,
                    provider,
                    entsoe_api_key=entsoe_api_key,
                    electricity_maps_api_key=electricity_maps_api_key,
                )
            except Exception:
                result = None

            if result is not None:
                value, forecast = result
                if forecast:
                    self.put_forecast(region, forecast, source=provider or "auto")
                else:
                    self.put(region, now, value, source=provider or "auto")
                return value

            if attempt < _FETCH_RETRIES - 1:
                time.sleep(_FETCH_RETRY_DELAY_S)

        return None

    def get_current(
        self,
        region: str,
        provider: Optional[str] = None,
        entsoe_api_key: Optional[str] = None,
        electricity_maps_api_key: Optional[str] = None,
    ) -> Optional[float]:
        """Return the current-hour intensity.  Safe to call at 1-second intervals.

        Maintains a per-instance in-memory cache so the hot path (same hour,
        same process) costs no IO.  When the clock hour rolls over, calls
        ``refresh()`` which checks the DB first and only hits the API (with
        the fetch-lock) when the DB has no entry for the new hour.
        """
        now = dt.datetime.now(dt.timezone.utc)
        hour_key = self._hour_key(now)

        if hour_key == self._mem_hour:
            return self._mem_value

        value = self.refresh(
            region,
            provider,
            entsoe_api_key=entsoe_api_key,
            electricity_maps_api_key=electricity_maps_api_key,
        )
        self._mem_hour = hour_key
        self._mem_value = value
        return value


# ---------------------------------------------------------------------------
# Power model
# ---------------------------------------------------------------------------


def estimate_power_w(
    resource_consumption: Dict[str, Any],
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> float:
    """Estimate mean power draw (W) from resource consumption stats.

    Uses idle/loaded bounds from *partition_config* when available; otherwise
    scales *cpu_tdp_w* by mean CPU utilisation.  GPU uses measured watts.
    Memory estimated at ``_MEMORY_W_PER_GB`` W/GB.
    """
    cpu_util = max(
        0.0, min(resource_consumption.get("cpu_percent_avg", 0.0) / 100.0, 1.0)
    )

    if (
        partition_config
        and "power_idle_w" in partition_config
        and "power_loaded_w" in partition_config
    ):
        idle = float(partition_config["power_idle_w"])
        loaded = float(partition_config["power_loaded_w"])
        cpu_power = idle + (loaded - idle) * cpu_util
    else:
        cpu_power = cpu_tdp_w * cpu_util

    gpu_power = resource_consumption.get("gpu_power_w_avg", 0.0) or 0.0
    mem_gb = resource_consumption.get("memory_rss_mb_avg", 0.0) / 1024.0
    return cpu_power + gpu_power + mem_gb * _MEMORY_W_PER_GB


# ---------------------------------------------------------------------------
# Per-job CO2 estimates
# ---------------------------------------------------------------------------


def estimate_job_co2(
    resource_consumption: Dict[str, Any],
    carbon_intensity_g_per_kwh: float,
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Estimate CO2eq for a single job from its resource summary."""
    duration_s = resource_consumption.get("duration_seconds", 0.0)
    power_w = estimate_power_w(resource_consumption, cpu_tdp_w, partition_config)
    energy_kwh = (power_w * duration_s) / 3_600_000.0
    co2_g = energy_kwh * carbon_intensity_g_per_kwh
    return {
        "energy_kwh": round(energy_kwh, 6),
        "co2_g": round(co2_g, 4),
        "carbon_intensity_g_per_kwh": carbon_intensity_g_per_kwh,
        "power_w": round(power_w, 2),
        "duration_seconds": duration_s,
    }


def estimate_job_co2_from_samples(
    resource_samples: List[Dict[str, Any]],
    fallback_intensity: Optional[float] = None,
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Timeline-matched CO2 estimate using per-sample carbon intensity.

    Uses the ``co2_g_per_kwh`` field embedded in each sample (written at
    collection time by ``ResourceMonitor``).  When a sample lacks the field,
    ``fallback_intensity`` is used if provided; otherwise that interval is
    excluded from the CO2 total (energy is still counted).

    Returns an empty dict if fewer than 2 samples are available.
    """
    if len(resource_samples) < 2:
        return {}

    total_co2_g = 0.0
    total_energy_kwh = 0.0
    total_power_w_sum = 0.0
    total_intensity_sum = 0.0
    n_intervals = 0
    n_with_intensity = 0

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

        intensity = s0.get("co2_g_per_kwh", fallback_intensity)

        total_energy_kwh += energy_kwh
        total_power_w_sum += power_w
        n_intervals += 1

        if intensity is not None:
            total_co2_g += energy_kwh * intensity
            total_intensity_sum += intensity
            n_with_intensity += 1

    if n_intervals == 0:
        return {}

    duration_s = resource_samples[-1].get("elapsed_seconds", 0.0) - resource_samples[
        0
    ].get("elapsed_seconds", 0.0)
    avg_intensity = (
        round(total_intensity_sum / n_with_intensity, 1) if n_with_intensity else None
    )
    avg_power_w = round(total_power_w_sum / n_intervals, 2)

    return {
        "co2_g": round(total_co2_g, 4),
        "energy_kwh": round(total_energy_kwh, 6),
        "carbon_intensity_g_per_kwh": avg_intensity,
        "power_w_avg": avg_power_w,
        "duration_seconds": round(duration_s, 2),
        "method": "timeline",
    }


def estimate_workflow_co2(
    runtime: Dict[str, Any],
    carbon_intensity_g_per_kwh: float,
    cpu_tdp_w: float = 100.0,
    partition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Aggregate CO2eq across all jobs in a pipeline runtime dict."""
    total_co2_g = 0.0
    total_energy_kwh = 0.0
    jobs: Dict[str, Any] = {}
    for run_id, job in runtime.items():
        rc = job.get("resource_consumption")
        if not rc:
            continue
        result = estimate_job_co2(
            rc, carbon_intensity_g_per_kwh, cpu_tdp_w, partition_config
        )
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


def pipeline_power_curve(
    pipeline_runtime: Dict[str, Any],
    bin_minutes: float = 30.0,
    default_cpu_tdp_w: float = 100.0,
) -> List[Dict[str, Any]]:
    """Binned power (W) and energy (Wh) estimate across all pipeline jobs.

    Uses cpu_tdp_w / power_idle_w / power_loaded_w stored in each job's
    resource_consumption (written there by write_co2_estimate in snippets.py).
    Falls back to default_cpu_tdp_w when those fields are absent (e.g. older
    pipeline_runtime.yaml files).  Concurrent jobs are summed — the result
    represents total instantaneous pipeline power, not per-job.

    GPU power comes from the gpu_w field in resource_timeline points (set when
    nvml power readings are available).  If absent, GPU contributes 0 W.

    bin_minutes: width of each time bin in minutes (default 30).  Pipelines
    shorter than one bin produce a single bin covering the full duration.
    """
    intervals = []
    for key, job in pipeline_runtime.items():
        if key.startswith("__") or not isinstance(job, dict):
            continue
        timeline = job.get("resource_timeline", [])
        rc = job.get("resource_consumption") or {}
        cpu_tdp_w = rc.get("cpu_tdp_w", default_cpu_tdp_w)
        partition_config: Optional[Dict[str, Any]] = None
        if "power_idle_w" in rc and "power_loaded_w" in rc:
            partition_config = {
                "power_idle_w": rc["power_idle_w"],
                "power_loaded_w": rc["power_loaded_w"],
            }
        if len(timeline) >= 2:
            for i in range(len(timeline) - 1):
                pt0, pt1 = timeline[i], timeline[i + 1]
                try:
                    ts0 = dt.datetime.fromisoformat(pt0["t"]).timestamp()
                    ts1 = dt.datetime.fromisoformat(pt1["t"]).timestamp()
                    if ts1 <= ts0:
                        continue
                    sample_rc = {
                        "cpu_percent_avg": pt0.get("cpu", 0.0),
                        "memory_rss_mb_avg": pt0.get("mem_gb", 0.0) * 1024.0,
                        "gpu_power_w_avg": pt0.get("gpu_w", 0.0),
                    }
                    power_w = estimate_power_w(sample_rc, cpu_tdp_w, partition_config)
                    intervals.append((ts0, ts1, power_w))
                except (KeyError, ValueError, TypeError):
                    continue
        elif rc.get("duration_seconds", 0.0) > 0:
            # Job ran too fast for a second timeline point — synthesise a single
            # interval from the summary stats in resource_consumption.
            try:
                anchor = timeline[0]["t"] if timeline else job.get("started_at")
                if anchor is None:
                    continue
                ts0 = dt.datetime.fromisoformat(str(anchor)).timestamp()
                ts1 = ts0 + rc["duration_seconds"]
                sample_rc = {
                    "cpu_percent_avg": rc.get("cpu_percent_avg", 0.0),
                    "memory_rss_mb_avg": rc.get("memory_rss_mb_avg", 0.0),
                    "gpu_power_w_avg": rc.get("gpu_power_w_avg", 0.0),
                }
                power_w = estimate_power_w(sample_rc, cpu_tdp_w, partition_config)
                intervals.append((ts0, ts1, power_w))
            except (KeyError, ValueError, TypeError):
                continue

    if not intervals:
        return []

    t_start = min(iv[0] for iv in intervals)
    t_end = max(iv[1] for iv in intervals)
    duration = t_end - t_start
    if duration <= 0:
        return []

    bin_size = bin_minutes * 60.0
    n_bins = max(
        1,
        int(duration / bin_size)
        + (1 if duration > bin_size * int(duration / bin_size) else 0),
    )
    power_contrib = [0.0] * n_bins
    energy_wh = [0.0] * n_bins

    for iv_start, iv_end, power_w in intervals:
        b0 = max(0, min(int((iv_start - t_start) / bin_size), n_bins - 1))
        b1 = max(0, min(int((iv_end - t_start) / bin_size), n_bins - 1))
        for b in range(b0, b1 + 1):
            bin_start = t_start + b * bin_size
            overlap = min(iv_end, bin_start + bin_size) - max(iv_start, bin_start)
            if overlap <= 0:
                continue
            power_contrib[b] += power_w * overlap / bin_size
            energy_wh[b] += power_w * overlap / 3600.0

    return [
        {
            "t": dt.datetime.fromtimestamp(t_start + (i + 0.5) * bin_size).isoformat(),
            "power_w": round(power_contrib[i], 1),
            "energy_wh": round(energy_wh[i], 6),
        }
        for i in range(n_bins)
    ]


# ---------------------------------------------------------------------------
# Partition power benchmarking (RAPL / TDP fallback)
# ---------------------------------------------------------------------------


def _read_rapl_energy_uj() -> Optional[float]:
    """Sum energy (µJ) across all RAPL package domains, or ``None``."""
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
    """Rough CPU TDP (W) from /proc/cpuinfo model string."""
    try:
        with open("/proc/cpuinfo") as f:
            content = f.read()
    except OSError:
        return None
    match = re.search(r"model name\s*:\s*(.+)", content)
    if not match:
        return None
    model = match.group(1).lower()
    if "xeon" in model or "epyc" in model or "threadripper" in model:
        return 150.0
    if "i9" in model or "ryzen 9" in model:
        return 95.0
    return 65.0


def benchmark_partition_power(duration_s: float = 20.0) -> Dict[str, Any]:
    """Measure idle and loaded CPU power using RAPL; falls back to TDP estimate.

    Args:
        duration_s: Seconds for each measurement phase (default 20).

    Returns:
        Dict with ``power_idle_w``, ``power_loaded_w``, ``method``
        (``"rapl"`` or ``"tdp_estimate"``), and optional ``cpu_model``.
    """
    result: Dict[str, Any] = {}

    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    result["cpu_model"] = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass

    e0 = _read_rapl_energy_uj()
    if e0 is not None:
        t0 = time.monotonic()
        time.sleep(duration_s)
        t1 = time.monotonic()
        e1 = _read_rapl_energy_uj()

        idle_w: Optional[float] = None
        if e1 is not None and e1 >= e0:
            idle_w = (e1 - e0) / 1e6 / (t1 - t0)

        busy_code = (
            "import time; end=time.monotonic()+"
            + repr(float(duration_s))
            + "\nwhile time.monotonic()<end: sum(i*i for i in range(10000))"
        )
        n = os.cpu_count() or 1
        e2 = _read_rapl_energy_uj()
        t2 = time.monotonic()
        procs = [subprocess.Popen([sys.executable, "-c", busy_code]) for _ in range(n)]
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

    tdp = _cpu_tdp_from_proc() or 65.0
    result["power_idle_w"] = round(tdp * _IDLE_TDP_FRACTION, 1)
    result["power_loaded_w"] = round(tdp, 1)
    result["method"] = "tdp_estimate"
    result["tdp_w"] = tdp
    return result
