import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pype.pype_modules.queues import scaleway as scw

GB = 10**9


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(
        scw, "_DEFAULT_VOLUME_POOL_REGISTRY", str(tmp_path / "pool.json")
    )
    log = SimpleNamespace(log=MagicMock())
    return log


def _api(vols):
    api = MagicMock()
    api.list_volumes.return_value = [
        {"id": k, "size": s * GB, "status": st} for k, (s, st) in vols.items()
    ]
    return api


def _fill(log, ages):
    for vid, age in ages.items():
        scw._pool_add(vid, "input", log)
    data = scw._pool_read(log)
    for vid, age in ages.items():
        data[vid]["created_at"] = time.time() - age
    scw._pool_write(lambda d: d.update(data), log)


def test_cap_drops_largest_first_and_keeps_in_use(pool):
    _fill(pool, {"big": 10, "small": 10, "busy": 10, "gone": 10})
    api = _api({"big": (200, "available"), "small": (50, "available"),
                "busy": (300, "in_use")})
    scw._pool_prune(api, pool, max_gb=100, ttl=3600)
    assert [c.args[0] for c in api.delete_volume.call_args_list] == ["big"]
    left = scw._pool_read(pool)
    assert set(left) == {"small", "busy"}  # gone forgotten, busy untouched


def test_expired_idle_volume_is_deleted_even_under_cap(pool):
    _fill(pool, {"old": 7200, "new": 10})
    api = _api({"old": (1, "available"), "new": (1, "available")})
    scw._pool_prune(api, pool, max_gb=100, ttl=3600)
    assert [c.args[0] for c in api.delete_volume.call_args_list] == ["old"]
