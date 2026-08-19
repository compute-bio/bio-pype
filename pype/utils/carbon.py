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
fetch_intensity(region, provider, ...) -> (IntensityRecord, list) | None
    Fetch current intensity from the configured provider.

CarbonCache
    File-backed hourly cache, shared by every process on the machine or the
    shared filesystem, with a fetch-lock that limits API calls to roughly one
    per hour.  Values carry a quality label and a weak value is replaced by a
    better one within the same hour.

estimate_job_co2(resource_consumption, carbon_intensity_g_per_kwh, ...) -> dict
estimate_job_co2_from_samples(resource_samples, fallback_intensity, ...) -> dict
estimate_workflow_co2(runtime, carbon_intensity_g_per_kwh, ...) -> dict
benchmark_partition_power(duration_s) -> dict
find_green_window(forecast, duration_hours, deadline) -> dict | None
"""

from __future__ import annotations

import datetime as dt
import errno
import json
import logging
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Optional

import carbon_intensity
from carbon_intensity import IntensityRecord, ProviderConfig, resolve_zone

# Watts per logical CPU, used when a caller supplies neither value.  This is
# the resolved setting, not the declared default, so recomputing a stored run
# that predates these fields uses the values configured here rather than a
# generic constant.  Imported rather than restated so it cannot drift from
# __config__.
from pype.__config__ import PYPE_POWER_IDLE_W as _DEFAULT_IDLE_W_PER_CORE
from pype.__config__ import PYPE_POWER_LOADED_W as _DEFAULT_LOADED_W_PER_CORE

log = logging.getLogger("pype.carbon")

# ---------------------------------------------------------------------------
# Constants — all tuneable numbers in one place
# ---------------------------------------------------------------------------

_HTTP_TIMEOUT_S: int = 5  # HTTP request timeout (seconds)
_FORECAST_HOURS: int = 24  # hours of ENTSO-E forecast fetched per call
_LOCK_TTL_S: int = 300  # fetch-lock TTL; stale after this many seconds
_FETCH_RETRIES: int = 3  # API attempts per fetch window
_FETCH_RETRY_DELAY_S: float = 1.0  # seconds between retry attempts
_MEMORY_W_PER_GB: float = 0.375  # DRAM power estimate (W per GB)
_IDLE_TDP_FRACTION: float = (
    0.35  # idle power as fraction of TDP (RAPL fallback)
)

# Refresh attempts happen at these minutes past the hour rather than once at
# the boundary.  compute.bio computes the fresh value at :05 and the solve
# takes time, so a single attempt at :00 locks in the day-ahead forecast for
# the whole hour.  Deliberately a module constant and not a config knob: it is
# "hourly, with two chances to improve", not a tuning surface.
_CHECKPOINT_MINUTES: tuple[int, ...] = (0, 20, 40)

# A worker waits this long past a checkpoint before fetching, which is how the
# coordinator gets first refusal without anybody checking whether a
# coordinator exists.  If one is alive it has already written the value; if it
# died, the grace expires and the first worker to get the lock takes over.
#
# This offset is the *only* thing a role changes about fetching: coordinators
# and workers run the same read and write code, on the same files, under the
# same lock.  Several coordinators on one host (one per run, since the run
# lock is per run) therefore race each other at each checkpoint exactly as
# workers do, and the loser reads what the winner wrote.
_WORKER_GRACE_S: float = 60.0

# A follower never fetches at all, whatever the offset.  It runs where the
# cache is local to the host and is seeded from outside, which is the cloud
# case: one instance per job, no shared filesystem, so the fetch-lock sheds
# nothing and every instance would call the API for itself.
_ROLE_FOLLOWER: str = "follower"
_ROLE_COORDINATOR: str = "coordinator"

# Spread each process's first attempt so a thousand snippets starting together
# do not all arrive at the checkpoint in the same second.  The lock is load
# shedding, not mutual exclusion — on NFS it cannot be relied on.
_STAGGER_MAX_S: float = 60.0

# How far back a previous hour's value may be reused when the current hour has
# nothing at all.  A labelled stale value beats an unlabelled constant.
#
# The short bound is there to stop a process that *could* fetch from quietly
# coasting on an old number and hiding a broken provider.  A follower can
# never fetch, so for it the bound is not choosing between stale and fresh but
# between a real measurement of that grid and a flat constant; it gets a day.
# Past a day the value no longer describes the same diurnal and weather
# pattern, and the constant is not clearly worse.
_STALE_MAX_AGE_H: int = 3
_FOLLOWER_STALE_MAX_AGE_H: int = 24

# Two intensities closer than this are the same answer.  Used to tell a
# genuinely re-issued forecast from the same one served again, so that
# re-writing a file means the number actually moved.
_VALUE_EPSILON_G: float = 0.01

# A process killed between mkstemp and os.replace leaves its temporary file
# behind.  Nothing reads them, but nothing collected them either.
_TMP_STRAY_MAX_AGE_S: float = 86400.0

# One file per hour per region adds up: a single forecast fetch writes a day or
# two of them.  Nothing reads an hour older than this, so the coordinator drops
# them once per run.  Kept generous because the files are tiny and a wrong
# guess here only costs an extra API call.
_CACHE_RETENTION_DAYS: int = 7

# Quality vocabulary, ordered.  ``kind`` comes from carbon_intensity's
# IntensityRecord; the three rungs below "forecast" are pype's own.
_QUALITY_RANK: dict[str, int] = {
    "actual": 5,  # measured
    "estimated": 4,  # modelled for an hour not yet published
    "forecast": 3,  # day-ahead
    "stale": 2,  # a real value, but for an earlier hour
    "unknown": 1,  # a value from before quality was recorded
    # compute.bio's word for a solve that did not converge and fell back
    # internally.  Ranked below a day-ahead forecast on purpose: a forecast is
    # a real prediction of this hour, a non-converged solve is barely more
    # than the flat default it was seeded with.
    "degraded": 1,
    "fallback": 0,  # PYPE_CARBON_FALLBACK_G_PER_KWH, not measured at all
}

# What is worth another API call for the hour we are *in*.  It is "estimated",
# not "actual", on purpose: the ENTSO-E worker path cannot produce an actual by
# construction, and compute.bio publishes the actual an hour or more late.
# Targeting "actual" would make every process retry at every checkpoint for the
# whole hour, which is the stampede this is meant to avoid.
_TARGET_RANK: int = _QUALITY_RANK["estimated"]

# Kinds that mean "measured or modelled for this hour" when reporting coverage.
MEASURED_KINDS = ("actual", "estimated")


def quality_rank(kind: Optional[str]) -> int:
    """Rank of a quality label; unknown labels sort just above ``fallback``."""
    if not kind:
        return _QUALITY_RANK["unknown"]
    return _QUALITY_RANK.get(kind, _QUALITY_RANK["unknown"])


# Providers whose zone codes live in carbon_intensity's own namespace and can
# be alias-normalised (``DE`` -> ``DE_LU``, ``UK`` -> ``GB``).  Electricity
# Maps and compute.bio zones pass through verbatim — their codes overlap ours
# with different meanings (e.g. ``DE``, ``DK-DK1``).
_OWN_NAMESPACE_PROVIDERS = {"entsoe", "uk", "au"}


def find_green_window(
    forecast: list[dict[str, Any]],
    duration_hours: float = 1.0,
    deadline: Optional[dt.datetime] = None,
) -> Optional[dict[str, Any]]:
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
    best: Optional[dict[str, Any]] = None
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


def _records_to_slots(records: list[IntensityRecord]) -> list[dict[str, Any]]:
    """Convert IntensityRecords to the forecast slot dicts used by
    ``CarbonCache.put_forecast`` and ``find_green_window``.

    ``kind`` travels with the slot so a forecast written ahead of time is
    stored as a forecast and can later be replaced by a better value for the
    same hour.
    """
    return [
        {
            "timestamp": r.start,
            "co2_g_per_kwh": round(r.intensity_g_per_kwh, 1),
            "kind": r.kind,
            "source": r.source,
            "accounting": getattr(r, "accounting", "") or "",
            "total_mw": (
                round(sum(r.generation_mix.values()), 1)
                if r.mix_unit == "MW"
                else 0.0
            ),
        }
        for r in records
    ]


def fetch_intensity(
    region: str,
    provider: Optional[str] = None,
    entsoe_api_key: Optional[str] = None,
    electricity_maps_api_key: Optional[str] = None,
) -> Optional[tuple[IntensityRecord, list[dict[str, Any]]]]:
    """Fetch current carbon intensity from the configured provider.

    ``provider`` empty/None means auto-route by zone via the carbon_intensity
    registry.  Returns ``(record, forecast_slots)`` on success, ``None`` on any
    failure.  ``forecast_slots`` may be empty.  No fallback chain — if the
    configured provider fails, the caller decides what to do.

    The whole ``IntensityRecord`` is returned rather than its value, because
    the caller needs ``kind`` (how good the number is) and ``start`` (which
    hour it is actually for) to decide whether to keep it.
    """
    config = _provider_config(entsoe_api_key, electricity_maps_api_key)
    provider = provider or None
    if provider in _OWN_NAMESPACE_PROVIDERS:
        region = resolve_zone(region)
    try:
        record = carbon_intensity.get_current(region, config, provider=provider)
    except Exception as e:
        log.warning(
            "carbon fetch failed: provider=%s zone=%s %s: %s",
            provider or "auto",
            region,
            type(e).__name__,
            e,
        )
        return None
    if record is None:
        log.info(
            "carbon fetch returned no data: provider=%s zone=%s",
            provider or "auto",
            region,
        )
        return None

    try:
        forecast = _records_to_slots(
            carbon_intensity.get_forecast(region, config, provider=provider)
        )
    except Exception as e:
        log.info(
            "carbon forecast unavailable for zone=%s (%s: %s); "
            "current value kept",
            region,
            type(e).__name__,
            e,
        )
        forecast = []

    return record, forecast


# ---------------------------------------------------------------------------
# File-backed cache
# ---------------------------------------------------------------------------


@dataclass
class IntensityValue:
    """One cached intensity, with the provenance needed to judge it.

    ``kind`` is the quality label (see ``_QUALITY_RANK``); ``hour`` is the UTC
    hour the value describes, which is not always the hour it was read in — a
    value carried over from an earlier hour is labelled ``stale``.
    """

    value: float
    kind: str = "unknown"
    source: str = ""
    accounting: str = ""
    hour: Optional[dt.datetime] = None

    @property
    def rank(self) -> int:
        return quality_rank(self.kind)

    @property
    def measured(self) -> bool:
        """True when the number describes the hour it is used for."""
        return self.kind in MEASURED_KINDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "co2_g_per_kwh": self.value,
            "kind": self.kind,
            "source": self.source,
            "accounting": self.accounting,
            "hour": self.hour.isoformat() if self.hour else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Optional["IntensityValue"]:
        try:
            value = float(data["co2_g_per_kwh"])
        except (KeyError, TypeError, ValueError):
            return None
        hour = data.get("hour")
        parsed: Optional[dt.datetime] = None
        if hour:
            try:
                parsed = dt.datetime.fromisoformat(str(hour))
            except ValueError:
                parsed = None
        return cls(
            value=value,
            # A file written before quality was recorded reads back as
            # "unknown" rather than being counted as a measurement.
            kind=str(data.get("kind") or "unknown"),
            source=str(data.get("source") or ""),
            accounting=str(data.get("accounting") or ""),
            hour=parsed,
        )


class CarbonCache:
    """Hourly carbon intensity cache shared by every process on a filesystem.

    One small JSON file per region per hour, written with ``os.replace``.  It
    replaced a SQLite database, for two reasons: SQLite's WAL does not work on
    NFS, which is where pype normally runs; and a schema change silently broke
    every worker until the file was deleted by hand, because the table was
    created with ``IF NOT EXISTS`` and no version.  There is no schema here to
    break, and an unreadable file is simply overwritten by the next better
    value.

    Reads need no lock at all: ``put`` finishes with ``os.replace`` onto a
    temporary file in the same directory, and that rename is atomic server
    side on NFSv3 and v4, so a reader opens either the old file or the new
    one and never a partial write.

    Three properties then hold, and only the first depends on the fetch-lock,
    which is load shedding rather than mutual exclusion:

    - **Writes upgrade, never poison.**  A value is replaced only by one of
      better quality, or by an equally good one that says something different.
      Since ``put`` is reached only from ``refresh`` under the lock, writes are
      serialised and the better answer survives.  If the lock fails completely
      the property weakens to bounded and self-healing rather than absolute:
      two writes landing inside the same read-to-replace window can leave the
      weaker one, which then ranks below ``_TARGET_RANK`` and is retried at the
      next checkpoint.  Either way it beats the old cache's ``INSERT OR
      IGNORE``, where one bad first answer owned the hour outright.
    - **Reads are idempotent.**  Re-reading returns the current best value.
    - **Failures expire quickly.**  A failed fetch does not commit the process
      to no data for the rest of the hour; it is retried at the next
      checkpoint.

    Attempts happen at ``_CHECKPOINT_MINUTES`` past the hour.  A coordinator
    attempts at the checkpoint; a worker waits ``_WORKER_GRACE_S`` plus a
    per-process stagger; a follower never attempts.  Nobody checks anybody: if
    a coordinator is alive it simply gets there first, and if it dies mid-hour
    the grace expires and the first worker to take the lock takes over.

    Losing a race costs nothing, because a process that could not take the
    lock re-reads before falling back.  That matters more than it sounds: the
    run lock is per run, so two pipelines are two coordinators with the same
    zero offset, arriving at every checkpoint in the same instant.
    """

    def __init__(self, cache_dir: str, role: str = "worker"):
        self.cache_dir = cache_dir
        self.role = role
        self._usable = True
        self._warned_unusable = False
        # Spread first attempts: without this, every snippet that starts near
        # a checkpoint asks in the same second and the lock cannot help.
        self._stagger = (
            0.0
            if role == _ROLE_COORDINATOR
            else random.uniform(0.0, _STAGGER_MAX_S)
        )
        # Who wrote a given hour, recorded in the file itself. Purely
        # diagnostic: with one file per hour it is the quickest way to tell a
        # coordinator's value from a worker's take-over, or a seeded one.
        self._writer = {
            "written_by": role,
            "written_host": _hostname(),
            "written_pid": os.getpid(),
        }
        self._memo: Optional[IntensityValue] = None
        self._memo_until: Optional[dt.datetime] = None
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
        except OSError as e:
            self._mark_unusable(f"cannot create {self.cache_dir}: {e}")
        if role == _ROLE_COORDINATOR:
            # Once per run, by the one process there is exactly one of. A
            # worker must never do this: it would be a directory walk per
            # snippet, on a filesystem that is usually NFS.
            self.prune()

    # -- paths ---------------------------------------------------------------

    def _mark_unusable(self, reason: str) -> None:
        """Disable the shared cache and say so, exactly once per process.

        There is no shared substitute: with no common file, every process
        fetches for itself.  To keep that from becoming a request storm the
        memo is held for the whole hour in this mode, so the cost is one call
        per process per hour rather than one per checkpoint.
        """
        self._usable = False
        if not self._warned_unusable:
            self._warned_unusable = True
            log.warning(
                "carbon cache unusable (%s); falling back to one API call per "
                "process per hour, and no value is shared between processes",
                reason,
            )

    @staticmethod
    def _hour_key(ts: dt.datetime) -> str:
        utc = ts.astimezone(dt.timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        return utc.strftime("%Y-%m-%dT%H")

    @staticmethod
    def _safe_region(region: str) -> str:
        """Zone ids are path components; keep them to characters that are."""
        return re.sub(r"[^A-Za-z0-9_.-]", "_", region or "unknown")

    def _region_dir(self, region: str) -> str:
        return os.path.join(self.cache_dir, self._safe_region(region))

    def _slot_path(self, region: str, hour: dt.datetime) -> str:
        return os.path.join(
            self._region_dir(region), self._hour_key(hour) + ".json"
        )

    # -- read / write --------------------------------------------------------

    def get(self, region: str, hour: dt.datetime) -> Optional[IntensityValue]:
        """Return the cached value for *region* at *hour*, or ``None``.

        A missing file and an unreadable one are both reported as ``None``,
        but only the second is logged: a miss is the normal state at the top
        of the hour, a corrupt file is not.
        """
        if not self._usable:
            return None
        path = self._slot_path(region, hour)
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            log.warning(
                "carbon cache entry %s unreadable (%s); ignoring", path, e
            )
            return None
        return IntensityValue.from_dict(data)

    def put(
        self, region: str, hour: dt.datetime, value: IntensityValue
    ) -> bool:
        """Store *value* for *hour* if it says something better or new.

        Returns True when written.  Two rules, in order:

        - Higher quality wins, so an hour that first received a forecast is
          still corrected to an estimate or an actual later in the same hour.
        - At equal quality the arriving value wins if the number moved.  A
          ``put`` is always the newest thing in play, and for a fixed target
          hour a later issue means a shorter lead time, so a forecast re-issued
          twenty minutes ago supersedes one issued two days ago.  Without this
          they tie on rank and the stale one owns the hour until an estimate
          arrives, which is exactly the case that is not guaranteed.

        Equal quality and the same number is a no-op and is skipped, so the
        file's mtime moves only when the value really changed.  Cloud queues
        watch that mtime to decide when to re-seed their instances.
        """
        if not self._usable:
            return False
        existing = self.get(region, hour)
        if existing is not None:
            if existing.rank > value.rank:
                return False
            if (
                existing.rank == value.rank
                and abs(existing.value - value.value) < _VALUE_EPSILON_G
            ):
                return False

        path = self._slot_path(region, hour)
        payload = value.to_dict()
        payload["written_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        payload.update(self._writer)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=os.path.dirname(path), prefix=".tmp-", suffix=".json"
            )
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(payload, f)
                os.replace(tmp, path)
            except BaseException:
                _unlink_quietly(tmp)
                raise
        except OSError as e:
            self._mark_unusable(f"cannot write {path}: {e}")
            return False
        return True

    def put_forecast(self, region: str, forecast: list[dict[str, Any]]) -> None:
        """Store forecast slots, one file per hour.

        Written at forecast quality, so the current hour's real value replaces
        its own forecast as soon as one is obtained.
        """
        for slot in forecast:
            try:
                hour = slot["timestamp"]
                value = IntensityValue(
                    value=float(slot["co2_g_per_kwh"]),
                    kind=str(slot.get("kind") or "forecast"),
                    source=str(slot.get("source") or ""),
                    accounting=str(slot.get("accounting") or ""),
                    hour=hour,
                )
            except (KeyError, TypeError, ValueError) as e:
                log.info("skipping malformed forecast slot (%s)", e)
                continue
            self.put(region, hour, value)

    def prune(self, retention_days: int = _CACHE_RETENTION_DAYS) -> int:
        """Delete cached hours older than *retention_days*.  Returns the count.

        Only hours in the past are considered, so a forecast cached a day or
        two ahead is never removed before it is used.  Failure to prune is not
        a failure of the cache, so it is logged and ignored rather than
        marking the cache unusable.
        """
        if not self._usable:
            return 0
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(
            days=retention_days
        )
        removed = 0
        try:
            regions = os.listdir(self.cache_dir)
        except OSError as e:
            log.info("carbon cache prune skipped (%s)", e)
            return 0
        for region_name in regions:
            region_path = os.path.join(self.cache_dir, region_name)
            try:
                entries = os.listdir(region_path)
            except OSError:
                continue
            for entry in entries:
                stem, ext = os.path.splitext(entry)
                if entry.startswith(".tmp-"):
                    # Left by a process killed between mkstemp and os.replace.
                    # Keyed on age, not on an hour: the name carries none.
                    stray = os.path.join(region_path, entry)
                    try:
                        age = time.time() - os.path.getmtime(stray)
                    except OSError:
                        continue
                    if age > _TMP_STRAY_MAX_AGE_S:
                        _unlink_quietly(stray)
                        removed += 1
                    continue
                if ext not in (".json", ".lock"):
                    continue
                try:
                    hour = dt.datetime.strptime(stem, "%Y-%m-%dT%H").replace(
                        tzinfo=dt.timezone.utc
                    )
                except ValueError:
                    continue
                if hour < cutoff:
                    _unlink_quietly(os.path.join(region_path, entry))
                    removed += 1
        if removed:
            log.debug(
                "carbon cache: pruned %d entries older than %d days",
                removed,
                retention_days,
            )
        return removed

    def _most_recent(
        self, region: str, now: dt.datetime
    ) -> Optional[IntensityValue]:
        """Best real value from a recent past hour, relabelled ``stale``.

        The last rung of the ladder, below anything for the current hour and
        above the flat fallback: an hour-old measurement of the same grid is a
        far better guess than a constant, provided it is labelled as such.

        A follower reaches back much further, because it cannot fetch and its
        cache is only re-seeded from outside.  See
        ``_FOLLOWER_STALE_MAX_AGE_H``.
        """
        max_age = (
            _FOLLOWER_STALE_MAX_AGE_H
            if self.role == _ROLE_FOLLOWER
            else _STALE_MAX_AGE_H
        )
        for back in range(1, max_age + 1):
            found = self.get(region, now - dt.timedelta(hours=back))
            if found is not None and found.rank > _QUALITY_RANK["stale"]:
                return IntensityValue(
                    value=found.value,
                    kind="stale",
                    source=found.source,
                    accounting=found.accounting,
                    hour=found.hour,
                )
        return None

    # -- fetch-lock ----------------------------------------------------------

    def _lock_path(self, region: str, hour: dt.datetime) -> str:
        return os.path.join(
            self._region_dir(region), self._hour_key(hour) + ".lock"
        )

    def _try_lock(self, region: str, hour: dt.datetime) -> bool:
        """Try to become the process that calls the API for this hour.

        Returning False costs nothing but a skipped attempt: whoever holds the
        lock writes a value that this process reads at the next checkpoint.
        A lock older than ``_LOCK_TTL_S`` is stale and is taken over, which is
        also what gives a failed fetch its backoff — the failing process
        leaves the file behind.
        """
        if not self._usable:
            return False
        path = self._lock_path(region, hour)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError as e:
            self._mark_unusable(f"cannot create {os.path.dirname(path)}: {e}")
            return False

        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                try:
                    age = time.time() - os.path.getmtime(path)
                except OSError:
                    return False
                if age < _LOCK_TTL_S:
                    return False
                _unlink_quietly(path)  # stale holder; try once more
                continue
            except OSError as e:
                log.info(
                    "carbon fetch lock unavailable (%s); skipping attempt", e
                )
                return False
            with os.fdopen(fd, "w") as f:
                f.write(f"{os.getpid()}@{_hostname()} {time.time():.0f}\n")
            return True
        return False

    def _release_lock(self, region: str, hour: dt.datetime) -> None:
        """Release after a successful fetch so a better value may be sought.

        Not called after a failure: the lock file is left in place and its age
        becomes the backoff, which keeps a failing endpoint from being hit by
        every process in turn.
        """
        _unlink_quietly(self._lock_path(region, hour))

    # -- checkpoints ---------------------------------------------------------

    @staticmethod
    def _checkpoint_start(now: dt.datetime) -> dt.datetime:
        """Start of the checkpoint window *now* falls in."""
        minute = max(m for m in _CHECKPOINT_MINUTES if m <= now.minute)
        return now.replace(minute=minute, second=0, microsecond=0)

    @staticmethod
    def _next_checkpoint(now: dt.datetime) -> dt.datetime:
        later = [m for m in _CHECKPOINT_MINUTES if m > now.minute]
        if later:
            return now.replace(minute=min(later), second=0, microsecond=0)
        return (now + dt.timedelta(hours=1)).replace(
            minute=min(_CHECKPOINT_MINUTES), second=0, microsecond=0
        )

    def _may_attempt(self, now: dt.datetime) -> bool:
        """True once this process's turn at the current checkpoint has come.

        A follower's turn never comes.  This is a hard never rather than a
        long grace because its cache is local to its host, so the fetch-lock
        is uncontended there and would shed nothing: every instance would call
        the API for itself, which is the stampede the whole design exists to
        avoid.
        """
        if self.role == _ROLE_FOLLOWER:
            return False
        offset = (
            0.0
            if self.role == _ROLE_COORDINATOR
            else _WORKER_GRACE_S + self._stagger
        )
        return now >= self._checkpoint_start(now) + dt.timedelta(seconds=offset)

    def _memo_deadline(self, now: dt.datetime) -> dt.datetime:
        """How long the in-process answer may be reused.

        Until the next checkpoint, so a weak or missing value gets another
        chance within the hour.  The previous cache memoised until the hour
        rolled over, including failures, which is what made a bad answer at
        :00:05 permanent for the hour.  With no shared cache there is nothing
        to re-read, so the memo runs to the end of the hour instead.
        """
        if not self._usable:
            return (now + dt.timedelta(hours=1)).replace(
                minute=0, second=0, microsecond=0
            )
        deadline = self._next_checkpoint(now)
        if self.role != _ROLE_COORDINATOR:
            deadline += dt.timedelta(seconds=_WORKER_GRACE_S + self._stagger)
        return deadline

    # -- high-level API ------------------------------------------------------

    def refresh(
        self,
        region: str,
        provider: Optional[str] = None,
        entsoe_api_key: Optional[str] = None,
        electricity_maps_api_key: Optional[str] = None,
    ) -> Optional[IntensityValue]:
        """Call the provider once and store whatever comes back.

        Takes the fetch-lock first; returns ``None`` without calling anything
        when another process holds it.  A record for an earlier hour — the AU
        and Electricity Maps providers can both return one — is stored under
        its own hour and reported as ``stale`` rather than being passed off as
        the current value.
        """
        now = dt.datetime.now(dt.timezone.utc)
        if not self._try_lock(region, now):
            return None

        result = None
        for attempt in range(_FETCH_RETRIES):
            try:
                result = fetch_intensity(
                    region,
                    provider,
                    entsoe_api_key=entsoe_api_key,
                    electricity_maps_api_key=electricity_maps_api_key,
                )
            except Exception as e:
                log.warning("carbon fetch raised %s: %s", type(e).__name__, e)
                result = None
            if result is not None:
                break
            if attempt < _FETCH_RETRIES - 1:
                time.sleep(_FETCH_RETRY_DELAY_S)

        if result is None:
            # Lock deliberately left in place: its age is the backoff.
            log.info(
                "carbon fetch gave nothing for zone=%s; retrying at the next "
                "checkpoint",
                region,
            )
            return None

        record, forecast = result
        if forecast:
            self.put_forecast(region, forecast)

        current_hour = now.replace(minute=0, second=0, microsecond=0)
        record_hour = record.start.astimezone(dt.timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        value = IntensityValue(
            value=float(record.intensity_g_per_kwh),
            kind=record.kind,
            source=record.source,
            accounting=getattr(record, "accounting", "") or "",
            hour=record_hour,
        )
        self.put(region, record_hour, value)
        self._release_lock(region, now)

        if record_hour < current_hour:
            # A real measurement, but not of this hour. One rule here covers
            # every provider, instead of auditing each for "is this now?".
            return IntensityValue(
                value=value.value,
                kind="stale",
                source=value.source,
                accounting=value.accounting,
                hour=record_hour,
            )
        return value

    def get_current(
        self,
        region: str,
        provider: Optional[str] = None,
        entsoe_api_key: Optional[str] = None,
        electricity_maps_api_key: Optional[str] = None,
    ) -> Optional[IntensityValue]:
        """Best available intensity for the current hour.  Safe to call often.

        The ladder, best first: a cached value for this hour that already
        meets the quality target; a fresh fetch, if this process's turn at the
        current checkpoint has come and it can take the lock; whatever the
        cache holds for this hour even if weak; a recent past hour's value,
        labelled ``stale``; nothing.  There is deliberately no constant at the
        bottom — a caller that wants one applies
        ``PYPE_CARBON_FALLBACK_G_PER_KWH`` itself and labels it ``fallback``.
        """
        now = dt.datetime.now(dt.timezone.utc)
        if self._memo_until is not None and now < self._memo_until:
            return self._memo

        value = self.get(region, now)
        if (value is None or value.rank < _TARGET_RANK) and self._may_attempt(
            now
        ):
            fetched = self.refresh(
                region,
                provider,
                entsoe_api_key=entsoe_api_key,
                electricity_maps_api_key=electricity_maps_api_key,
            )
            if fetched is None:
                # The lock was held, or the fetch failed.  Re-read either way:
                # whoever holds the lock has very likely just written a better
                # value than the one this process started with, and without
                # this the loser of the race serves a stale number until the
                # next checkpoint.  Not a corner case — two pipelines on one
                # host are two coordinators with the same zero offset, so one
                # of them loses every time.
                value = self.get(region, now) or value
            elif value is None or fetched.rank >= value.rank:
                # ``>=`` and not ``>``: at equal quality the value just
                # fetched is the more recently issued one.
                value = fetched

        if value is None:
            value = self._most_recent(region, now)

        self._memo = value
        self._memo_until = self._memo_deadline(now)
        return value


def _hostname() -> str:
    try:
        return os.uname().nodename
    except AttributeError:  # pragma: no cover - non-POSIX
        return "unknown"


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError as e:
        if e.errno != errno.ENOENT:
            log.debug("could not remove %s: %s", path, e)


# ---------------------------------------------------------------------------
# Power model
# ---------------------------------------------------------------------------


def _requested_ncpu(job: dict[str, Any]) -> Optional[float]:
    """CPUs a job asked for, from its runtime entry, or None.

    ``requirements`` is written per job by the pipeline machinery, so every
    job in a well-formed runtime has an ``ncpu``.  A missing or malformed one
    means something upstream did not declare what it needed, which affects far
    more than this estimate, so it is reported rather than absorbed.  The
    estimate still proceeds: None makes :func:`estimate_power_w` assume the job
    holds what it uses.
    """
    requirements = job.get("requirements")
    if not requirements:
        log.warning(
            "Job %r has no requirements: power will be estimated from measured "
            "CPU alone, and anything else keyed on requirements is unreliable.",
            job.get("name", "<unnamed>"),
        )
        return None
    raw = requirements.get("ncpu")
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning(
            "Job %r declares ncpu=%r, which is not a number: power will be "
            "estimated from measured CPU alone.",
            job.get("name", "<unnamed>"),
            raw,
        )
        return None


def estimate_power_w(
    resource_consumption: dict[str, Any],
    power_idle_w: Optional[float] = None,
    power_loaded_w: Optional[float] = None,
    ncpu: Optional[float] = None,
) -> float:
    """Estimate mean power draw (W) from resource consumption stats.

    *power_idle_w* and *power_loaded_w* are **per logical CPU**, as measured by
    ``benchmark_partition_power``; unset, they fall back to the data-centre
    defaults in ``__config__``.  *ncpu* is the number of CPUs the job asked
    for.  GPU uses measured watts; memory is estimated at ``_MEMORY_W_PER_GB``
    W/GB.

    CPU power has two terms::

        idle_per_core * cores_held
        + (loaded_per_core - idle_per_core) * cores_busy

    ``cores_busy`` is ``cpu_percent / 100``, following the Unix convention where
    100% is one fully busy core, and is deliberately uncapped: a job that asks
    for 4 CPUs and runs 20 threads burned 20 cores' worth of energy.
    ``cores_held`` is ``max(ncpu, cores_busy)``, so a job blocked on I/O still
    carries the static draw of what it occupies, and a job exceeding its request
    carries the static draw of what it actually took.  With *ncpu* unknown the
    two collapse and the estimate reduces to ``loaded_per_core * cores_busy``.
    """
    cpu_percent = resource_consumption.get("cpu_percent_avg", 0.0)
    cores_busy = max(0.0, cpu_percent / 100.0)
    cores_held = max(float(ncpu or 0.0), cores_busy)

    idle = _DEFAULT_IDLE_W_PER_CORE if power_idle_w is None else float(power_idle_w)
    loaded = (
        _DEFAULT_LOADED_W_PER_CORE
        if power_loaded_w is None
        else float(power_loaded_w)
    )
    cpu_power = idle * cores_held + (loaded - idle) * cores_busy

    gpu_power = resource_consumption.get("gpu_power_w_avg", 0.0) or 0.0
    mem_gb = resource_consumption.get("memory_rss_mb_avg", 0.0) / 1024.0
    return cpu_power + gpu_power + mem_gb * _MEMORY_W_PER_GB


# ---------------------------------------------------------------------------
# Per-job CO2 estimates
# ---------------------------------------------------------------------------


def estimate_job_co2(
    resource_consumption: dict[str, Any],
    carbon_intensity_g_per_kwh: float,
    power_idle_w: Optional[float] = None,
    power_loaded_w: Optional[float] = None,
    ncpu: Optional[float] = None,
) -> dict[str, Any]:
    """Estimate CO2eq for a single job from its resource summary.

    Power arguments are per logical CPU; see :func:`estimate_power_w`.
    """
    duration_s = resource_consumption.get("duration_seconds", 0.0)
    power_w = estimate_power_w(
        resource_consumption, power_idle_w, power_loaded_w, ncpu
    )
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
    resource_samples: list[dict[str, Any]],
    fallback_intensity: Optional[float] = None,
    power_idle_w: Optional[float] = None,
    power_loaded_w: Optional[float] = None,
    ncpu: Optional[float] = None,
) -> dict[str, Any]:
    """Timeline-matched CO2 estimate using per-sample carbon intensity.

    Uses the ``co2_g_per_kwh`` field embedded in each sample (written at
    collection time by ``ResourceMonitor``).  When a sample lacks the field,
    ``fallback_intensity`` is used if provided; otherwise that interval is
    excluded from the CO2 total (energy is still counted).

    Seconds are accumulated per quality label into ``intensity_coverage`` so
    the result says how much of the run was actually measured rather than
    reporting one number of unknown provenance.  A sample carrying an
    intensity but no ``co2_kind`` predates the label and counts as
    ``unknown``; an interval covered by *fallback_intensity* counts as
    ``fallback``; one with no intensity at all counts as ``none`` and
    contributes energy but no CO2.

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
    coverage_s: dict[str, float] = {}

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
        power_w = estimate_power_w(
            sample_rc, power_idle_w, power_loaded_w, ncpu
        )
        energy_kwh = (power_w * dt_s) / 3_600_000.0

        intensity = s0.get("co2_g_per_kwh")
        kind = s0.get("co2_kind") or "unknown"
        if intensity is None:
            intensity = fallback_intensity
            kind = "fallback" if fallback_intensity is not None else "none"

        total_energy_kwh += energy_kwh
        total_power_w_sum += power_w
        n_intervals += 1
        coverage_s[kind] = coverage_s.get(kind, 0.0) + dt_s

        if intensity is not None:
            total_co2_g += energy_kwh * intensity
            total_intensity_sum += intensity
            n_with_intensity += 1

    if n_intervals == 0:
        return {}

    duration_s = resource_samples[-1].get(
        "elapsed_seconds", 0.0
    ) - resource_samples[0].get("elapsed_seconds", 0.0)
    avg_intensity = (
        round(total_intensity_sum / n_with_intensity, 1)
        if n_with_intensity
        else None
    )
    avg_power_w = round(total_power_w_sum / n_intervals, 2)

    result = {
        "co2_g": round(total_co2_g, 4),
        "energy_kwh": round(total_energy_kwh, 6),
        "carbon_intensity_g_per_kwh": avg_intensity,
        "power_w_avg": avg_power_w,
        "duration_seconds": round(duration_s, 2),
        "method": "timeline",
    }
    if coverage_s:
        result["intensity_coverage"] = {
            kind: round(seconds, 2)
            for kind, seconds in sorted(coverage_s.items())
        }
        result["measured_fraction"] = round(measured_fraction(coverage_s), 4)
    return result


def measured_fraction(coverage_s: dict[str, float]) -> float:
    """Share of covered time whose intensity describes the hour it was used in.

    ``stale``, ``forecast``, ``fallback`` and ``unknown`` are all real answers
    but none of them is a measurement of the time they cover, so only
    ``MEASURED_KINDS`` counts towards the numerator.
    """
    total = sum(coverage_s.values())
    if total <= 0:
        return 0.0
    measured = sum(s for k, s in coverage_s.items() if k in MEASURED_KINDS)
    return measured / total


def estimate_workflow_co2(
    runtime: dict[str, Any],
    carbon_intensity_g_per_kwh: float,
    power_idle_w: Optional[float] = None,
    power_loaded_w: Optional[float] = None,
) -> dict[str, Any]:
    """Aggregate CO2eq across all jobs in a pipeline runtime dict.

    Power arguments are per logical CPU.  Each job's ``ncpu`` is read from its
    own ``requirements``, so a pipeline of differently sized steps is priced
    step by step rather than on one figure.
    """
    total_co2_g = 0.0
    total_energy_kwh = 0.0
    jobs: dict[str, Any] = {}
    for run_id, job in runtime.items():
        rc = job.get("resource_consumption")
        if not rc:
            continue
        result = estimate_job_co2(
            rc,
            carbon_intensity_g_per_kwh,
            power_idle_w,
            power_loaded_w,
            _requested_ncpu(job),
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
    pipeline_runtime: dict[str, Any],
    bin_minutes: float = 15.0,
) -> list[dict[str, Any]]:
    """Binned power (W) and energy (Wh) estimate across all pipeline jobs.

    Uses the per-core power_idle_w / power_loaded_w stored in each job's
    resource_consumption (written there by write_co2_estimate in snippets.py),
    and the ncpu each job requested, from its own requirements.  Concurrent
    jobs are summed — the result represents total instantaneous pipeline power,
    not per-job.

    GPU power comes from the gpu_w field in resource_timeline points (set when
    nvml power readings are available).  If absent, GPU contributes 0 W.

    bin_minutes: width of each time bin in minutes (default 15).  This is a
    pipeline-wide overview; per-job detail stays in each job's
    resource_timeline, which is not downsampled.  Binning finer than
    PYPE_QUEUE_POLL_INTERVAL gains nothing, since that is how often a timeline
    point is written.  Pipelines shorter than one bin produce a single bin
    covering the full duration.
    """
    intervals = []
    for key, job in pipeline_runtime.items():
        if key.startswith("__") or not isinstance(job, dict):
            continue
        timeline = job.get("resource_timeline", [])
        rc = job.get("resource_consumption") or {}
        power_idle_w = rc.get("power_idle_w")
        power_loaded_w = rc.get("power_loaded_w")
        ncpu = _requested_ncpu(job)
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
                    power_w = estimate_power_w(
                        sample_rc, power_idle_w, power_loaded_w, ncpu
                    )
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
                power_w = estimate_power_w(
                    sample_rc, power_idle_w, power_loaded_w, ncpu
                )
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
            overlap = min(iv_end, bin_start + bin_size) - max(
                iv_start, bin_start
            )
            if overlap <= 0:
                continue
            power_contrib[b] += power_w * overlap / bin_size
            energy_wh[b] += power_w * overlap / 3600.0

    return [
        {
            "t": dt.datetime.fromtimestamp(
                t_start + (i + 0.5) * bin_size
            ).isoformat(),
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


def _with_per_core(result: dict[str, Any], ncpu: int) -> dict[str, Any]:
    """Add the per-core figures the PYPE_POWER_* settings expect.

    The whole-package values are kept alongside them: they are the measurement,
    and normalising them away would leave nothing to re-derive or check against.
    """
    result["power_idle_w_per_core"] = round(result["power_idle_w"] / ncpu, 3)
    result["power_loaded_w_per_core"] = round(
        result["power_loaded_w"] / ncpu, 3
    )
    return result


def benchmark_partition_power(duration_s: float = 20.0) -> dict[str, Any]:
    """Measure idle and loaded CPU power using RAPL; falls back to TDP estimate.

    The loaded phase saturates every logical CPU, so ``power_loaded_w`` is a
    whole-package figure.  ``power_idle_w`` is whatever the machine draws while
    doing nothing, so **anything else running during the benchmark raises it**
    and narrows the idle-to-loaded range.  Run it on an idle machine; the
    snippet wrapping this declares an exclusive allocation, which covers a
    scheduler but not a workstation.

    Args:
        duration_s: Seconds for each measurement phase (default 20).

    Returns:
        Dict with ``power_idle_w`` / ``power_loaded_w`` (whole package),
        ``power_idle_w_per_core`` / ``power_loaded_w_per_core`` (what the
        ``PYPE_POWER_*`` settings take), ``cpu_count``, ``method``
        (``"rapl"`` or ``"tdp_estimate"``), optional ``cpu_model``, and
        ``loadavg_1min`` when readable.
    """
    result: dict[str, Any] = {}
    ncpu = os.cpu_count() or 1
    result["cpu_count"] = ncpu

    try:
        result["loadavg_1min"] = round(os.getloadavg()[0], 2)
    except (AttributeError, OSError) as e:
        # Not POSIX, or /proc unavailable.  Only costs the busy-machine hint.
        log.info("Load average unavailable, not recording it: %s", e)

    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    result["cpu_model"] = line.split(":", 1)[1].strip()
                    break
    except OSError as e:
        # The model string is what identifies the hardware these figures
        # belong to, so losing it makes the result harder to attribute later.
        log.warning("Could not read /proc/cpuinfo for the CPU model: %s", e)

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
        e2 = _read_rapl_energy_uj()
        t2 = time.monotonic()
        procs = [
            subprocess.Popen([sys.executable, "-c", busy_code])
            for _ in range(ncpu)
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
            return _with_per_core(result, ncpu)

    tdp = _cpu_tdp_from_proc() or 65.0
    result["power_idle_w"] = round(tdp * _IDLE_TDP_FRACTION, 1)
    result["power_loaded_w"] = round(tdp, 1)
    result["method"] = "tdp_estimate"
    result["tdp_w"] = tdp
    return _with_per_core(result, ncpu)
