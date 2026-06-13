"""CO2eq footprint estimation for pipeline steps and workflows.

Estimates CO2 emissions from resource consumption telemetry using a simple
CPU/GPU power model combined with an electricity carbon intensity value
(gCO2eq/kWh).

Carbon intensity is fetched from a single configured provider
(``PYPE_CO2EQ_SRC``):

- ``entsoe``          — ENTSO-E generation mix via ``ENTSOE_API_KEY``
- ``electricitymaps`` — Electricity Maps direct CO2eq via ``ELECTRICITY_MAPS_API_KEY``
- ``compute_bio``     — compute.bio API via ``COMPUTE_BIO_TOKEN`` / ``COMPUTE_BIO_API_URL``

No external dependencies — stdlib only (urllib, xml.etree, sqlite3, datetime).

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
from typing import Any, Dict, List, Optional, Tuple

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
    "Biomass": 0,  # biogenic — carbon-neutral per IPCC
    "Other renewable": 50,
    "Other": 300,
    "Waste": 330,
}

# Static country / zone averages (gCO2eq/kWh) — 2023 national approximations.
# Used as documentation / reference; not applied automatically.
# Set PYPE_CARBON_FALLBACK_G_PER_KWH to use a value when live data is absent.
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
    "IT_NORD": 320,
    "IT_CNOR": 360,
    "IT_CSUD": 380,
    "IT_SUD": 390,
    "IT_SICI": 400,
    "IT_SARD": 350,
    "NL": 290,
    "NO": 26,
    "NO1": 26,
    "NO2": 26,
    "NO3": 26,
    "NO4": 26,
    "NO5": 26,
    "PL": 756,
    "PT": 174,
    "RO": 280,
    "SE": 46,
    "SE1": 46,
    "SE2": 46,
    "SE3": 46,
    "SE4": 46,
    "SI": 230,
    "SK": 135,
    "TR": 339,
    "UK": 225,
    "EU": 300,
}

# ---------------------------------------------------------------------------
# ENTSO-E: psrType → EMISSION_FACTORS key, EIC area codes, XML namespace
# ---------------------------------------------------------------------------

PSRTYPE_MAP: Dict[str, str] = {
    "B01": "Biomass",
    "B02": "Fossil Brown coal/Lignite",
    "B04": "Fossil Gas",
    "B05": "Fossil Hard coal",
    "B06": "Fossil Oil",
    "B09": "Other renewable",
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

# Human-readable code → ENTSO-E EIC area code.
# Covers all zones present in COUNTRY_DEFAULTS plus common sub-regions.
_ENTSOE_AREA_CODES: Dict[str, str] = {
    "AT": "10YAT-APG------L",
    "BE": "10YBE----------2",
    "BG": "10YCA-BULGARIA-R",
    "CH": "10YCH-SWISSGRIDZ",
    "CZ": "10YCZ-CEPS-----N",
    "DE": "10Y1001A1001A82H",  # DE-LU bidding zone
    "DE_LU": "10Y1001A1001A82H",
    "DK1": "10YDK-1--------W",
    "DK_1": "10YDK-1--------W",
    "DK-DK1": "10YDK-1--------W",
    "DK2": "10YDK-2--------M",
    "DK_2": "10YDK-2--------M",
    "DK-DK2": "10YDK-2--------M",
    "ES": "10YES-REE------0",
    "FI": "10YFI-1--------U",
    "FR": "10YFR-RTE------C",
    "GB": "10YGB----------A",
    "GR": "10YGR-HTSO-----Y",
    "HR": "10YHR-HEP------M",
    "HU": "10YHU-MAVIR----U",
    "IE": "10Y1001A1001A59C",
    "IT_NORD": "10Y1001A1001A73I",
    "IT_CNOR": "10Y1001A1001A70O",
    "IT_CSUD": "10Y1001A1001A71M",
    "IT_SUD": "10Y1001A1001A72K",
    "IT_SICI": "10Y1001A1001A74G",
    "IT_SARD": "10Y1001A1001A75E",
    "NL": "10YNL----------L",
    "NO1": "10YNO-1--------2",
    "NO_1": "10YNO-1--------2",
    "NO2": "10YNO-2--------T",
    "NO_2": "10YNO-2--------T",
    "NO3": "10YNO-3--------J",
    "NO_3": "10YNO-3--------J",
    "NO4": "10YNO-4--------9",
    "NO_4": "10YNO-4--------9",
    "NO5": "10Y1001A1001A48H",
    "NO_5": "10Y1001A1001A48H",
    "PL": "10YPL-AREA-----S",
    "PT": "10YPT-REN------W",
    "RO": "10YRO-TEL------P",
    "SE1": "10Y1001A1001A44P",
    "SE_1": "10Y1001A1001A44P",
    "SE2": "10Y1001A1001A45N",
    "SE_2": "10Y1001A1001A45N",
    "SE3": "10Y1001A1001A46L",
    "SE_3": "10Y1001A1001A46L",
    "SE4": "10Y1001A1001A47J",
    "SE_4": "10Y1001A1001A47J",
    "SI": "10YSI-ELES-----O",
    "SK": "10YSK-SEPS-----K",
    "TR": "10YTR-TEIAS----W",
    "UK": "10YGB----------A",
}

_ENTSOE_NS = {"gl": "urn:iec62325.351:tc57wg16:451-6:generationloaddocument:3:0"}
_ENTSOE_BASE = "https://web-api.tp.entsoe.eu/api"

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _http_get_json(
    url: str, headers: Dict[str, str], timeout: int = _HTTP_TIMEOUT_S
) -> Any:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _http_get_xml(url: str, timeout: int = _HTTP_TIMEOUT_S) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


# ---------------------------------------------------------------------------
# ENTSO-E XML parsing
# ---------------------------------------------------------------------------


class EntsoeXmlParser:
    def __init__(self, xml_str: str):
        self.root = self._parse(xml_str)

    def _parse(self, xml_str):
        try:
            return ET.fromstring(xml_str)
        except ET.ParseError:
            return None

    def _get_psr_type(self, ts_element) -> Optional[str]:
        el = ts_element.find("gl:MktPSRType/gl:psrType", _ENTSOE_NS)
        return PSRTYPE_MAP.get(el.text.strip()) if el is not None and el.text else None

    def _parse_resolution_minutes(self, resolution: str) -> int:
        m = re.match(r"PT(\d+)([MH])", (resolution or "").upper())
        if not m:
            return 60
        v, u = int(m.group(1)), m.group(2)
        return v if u == "M" else v * 60

    def _parse_timestamp(self, s: str) -> Optional[dt.datetime]:
        try:
            return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None


def _parse_generation_xml(xml_str: str) -> Dict[str, float]:
    """Parse GL_MarketDocument actual generation XML → {fuel: latest_mw}."""
    parser = EntsoeXmlParser(xml_str)
    if parser.root is None:
        return {}
    generation: Dict[str, float] = {}
    for ts in parser.root.findall("gl:TimeSeries", _ENTSOE_NS):
        fuel = parser._get_psr_type(ts)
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


def _parse_forecast_xml(xml_str: str) -> Dict[dt.datetime, Dict[str, float]]:
    """Parse GL_MarketDocument forecast XML → {utc_datetime: {fuel: mw}}."""
    parser = EntsoeXmlParser(xml_str)
    if parser.root is None:
        return {}
    slots: Dict[dt.datetime, Dict[str, float]] = {}
    for ts in parser.root.findall("gl:TimeSeries", _ENTSOE_NS):
        fuel = parser._get_psr_type(ts)
        if not fuel:
            continue
        for period in ts.findall("gl:Period", _ENTSOE_NS):
            start_el = period.find("gl:timeInterval/gl:start", _ENTSOE_NS)
            res_el = period.find("gl:resolution", _ENTSOE_NS)
            if start_el is None or not start_el.text:
                continue
            period_start = parser._parse_timestamp(start_el.text)
            if period_start is None:
                continue
            res_min = parser._parse_resolution_minutes(
                res_el.text if res_el is not None else "PT60M"
            )
            for point in period.findall("gl:Point", _ENTSOE_NS):
                pos_el = point.find("gl:position", _ENTSOE_NS)
                qty_el = point.find("gl:quantity", _ENTSOE_NS)
                if pos_el is None or qty_el is None:
                    continue
                try:
                    slot_ts = period_start + dt.timedelta(
                        minutes=res_min * (int(pos_el.text) - 1)
                    )
                    mw = float(qty_el.text)
                except (ValueError, TypeError):
                    continue
                slot = slots.setdefault(slot_ts, {})
                slot[fuel] = slot.get(fuel, 0.0) + mw
    return slots


# ---------------------------------------------------------------------------
# ENTSO-E forecast → CO2 intensity slots
# ---------------------------------------------------------------------------


def forecast_carbon_intensity(
    api_key: str,
    country_code: str,
    hours_ahead: int = _FORECAST_HOURS,
) -> List[Dict[str, Any]]:
    """Return hourly CO2 intensity forecast for *country_code* using ENTSO-E.

    Fetches actual generation (3h lookback) for the non-renewable baseline,
    then substitutes wind+solar forecast slots.  Returns an empty list on any
    failure.  No external dependencies — uses the ENTSO-E REST API directly.
    """
    eic = _ENTSOE_AREA_CODES.get(country_code)
    if not eic or not api_key:
        return []

    now = dt.datetime.now(dt.timezone.utc)

    # 1. Actual generation for non-renewable baseline
    try:
        t_start = (now - dt.timedelta(hours=3)).strftime("%Y%m%d%H%M")
        t_end = now.strftime("%Y%m%d%H%M")
        xml = _http_get_xml(
            f"{_ENTSOE_BASE}?documentType=A75&processType=A16"
            f"&in_Domain={eic}&periodStart={t_start}&periodEnd={t_end}"
            f"&securityToken={api_key}"
        )
        actual_mix = _parse_generation_xml(xml.decode())
    except Exception:
        return []

    _renewable = {"Wind Offshore", "Wind Onshore", "Solar"}
    non_renewable = {f: mw for f, mw in actual_mix.items() if f not in _renewable}

    # 2. Wind+solar forecast
    try:
        f_start = now.strftime("%Y%m%d%H%M")
        f_end = (now + dt.timedelta(hours=hours_ahead)).strftime("%Y%m%d%H%M")
        xml = _http_get_xml(
            f"{_ENTSOE_BASE}?documentType=A69&processType=A01"
            f"&in_Domain={eic}&periodStart={f_start}&periodEnd={f_end}"
            f"&securityToken={api_key}"
        )
        renewable_slots = _parse_forecast_xml(xml.decode())
    except Exception:
        return []

    if not renewable_slots:
        return []

    result = []
    for slot_ts in sorted(renewable_slots):
        gen = dict(non_renewable)
        gen.update(renewable_slots[slot_ts])
        total_mw = sum(gen.values())
        if total_mw == 0:
            continue
        co2 = sum(
            (mw / total_mw) * EMISSION_FACTORS.get(fuel, EMISSION_FACTORS["Other"])
            for fuel, mw in gen.items()
        )
        result.append(
            {
                "timestamp": slot_ts,
                "co2_g_per_kwh": round(co2, 1),
                "total_mw": round(total_mw, 1),
            }
        )
    return result


def find_green_window(
    forecast: List[Dict[str, Any]],
    duration_hours: float = 1.0,
    deadline: Optional[dt.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Return the lowest-carbon contiguous window in *forecast*.

    Args:
        forecast: Sorted list of hourly slots from ``forecast_carbon_intensity``.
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
# Provider fetchers — each returns (current_value, forecast_slots) | None
# ---------------------------------------------------------------------------


def _fetch_entsoe_intensity(
    api_key: str,
    region: str,
) -> Optional[Tuple[float, List[Dict[str, Any]]]]:
    forecast = forecast_carbon_intensity(api_key, region)
    if not forecast:
        return None
    return forecast[0]["co2_g_per_kwh"], forecast


def _fetch_electricity_maps_intensity(
    api_key: str,
    zone: str,
) -> Optional[Tuple[float, List[Dict[str, Any]]]]:
    base = "https://api.electricitymap.org/v3"
    headers = {"auth-token": api_key, "Accept": "application/json"}
    try:
        data = _http_get_json(f"{base}/carbon-intensity/latest?zone={zone}", headers)
    except urllib.error.HTTPError as e:
        sys.stderr.write(f"[carbon] electricitymaps HTTP {e.code} zone={zone}\n")
        return None
    except Exception as e:
        sys.stderr.write(f"[carbon] electricitymaps {type(e).__name__}: {e}\n")
        return None

    value = data.get("carbonIntensity")
    if value is None:
        return None

    forecast: List[Dict[str, Any]] = []
    try:
        fdata = _http_get_json(f"{base}/carbon-intensity/forecast?zone={zone}", headers)
        for slot in fdata.get("forecast", []):
            try:
                ts = dt.datetime.fromisoformat(slot["datetime"].replace("Z", "+00:00"))
                forecast.append(
                    {
                        "timestamp": ts,
                        "co2_g_per_kwh": float(slot["carbonIntensity"]),
                        "total_mw": 0.0,
                    }
                )
            except (KeyError, ValueError):
                continue
    except Exception:
        pass

    return float(value), forecast


def _fetch_compute_bio_intensity(
    region: str,
) -> Optional[Tuple[float, List[Dict[str, Any]]]]:
    from pype.__config__ import COMPUTE_BIO_API_URL, COMPUTE_BIO_TOKEN

    if not COMPUTE_BIO_API_URL or not COMPUTE_BIO_TOKEN:
        return None
    url = f"{COMPUTE_BIO_API_URL.rstrip('/')}/carbon-intensity/current/"
    try:
        data = _http_get_json(
            url,
            {
                "Authorization": f"Token {COMPUTE_BIO_TOKEN}",
                "Accept": "application/json",
            },
        )
    except Exception:
        return None

    if not data.get("available"):
        return None

    zone = data.get("zone", "")
    if zone and region and zone != region:
        sys.stderr.write(
            f"[carbon] compute_bio zone mismatch: configured region={region!r} "
            f"but API returned zone={zone!r}; cache will be keyed by configured region\n"
        )
    value = data.get("consumption_intensity_g_per_kwh")
    if value is None:
        return None

    return float(value), []


def fetch_intensity(
    region: str,
    provider: str,
    entsoe_api_key: Optional[str] = None,
    electricity_maps_api_key: Optional[str] = None,
) -> Optional[Tuple[float, List[Dict[str, Any]]]]:
    """Fetch current carbon intensity from the single configured provider.

    Returns ``(current_g_per_kwh, forecast_slots)`` on success, ``None`` on
    any failure.  ``forecast_slots`` may be empty.  No fallback chain — if the
    configured provider fails, the caller decides what to do.
    """
    if provider == "entsoe":
        return _fetch_entsoe_intensity(entsoe_api_key or "", region)
    if provider == "electricitymaps":
        return _fetch_electricity_maps_intensity(electricity_maps_api_key or "", region)
    if provider == "compute_bio":
        return _fetch_compute_bio_intensity(region)
    return None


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
        2. No provider configured → return ``None``.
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

        if not provider:
            return None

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
                    self.put_forecast(region, forecast, source=provider)
                else:
                    self.put(region, now, value, source=provider)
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
