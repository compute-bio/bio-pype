import types
from unittest import mock

from pype.pype_modules.queues import scaleway as scw

Queue = scw.ScalewayQueue


def queue(server, terminate_ok=True):
    q = Queue.__new__(Queue)
    q.log = types.SimpleNamespace(log=mock.Mock())
    q._compute_api = mock.Mock()
    q._storage_api = mock.Mock()
    calls = {"n": 0}

    def get_server(_sid):
        calls["n"] += 1
        if calls["n"] == 1:
            return server
        raise RuntimeError("HTTP 404: not found")

    q._compute_api.get_server.side_effect = get_server
    if not terminate_ok:
        q._compute_api.server_action.side_effect = RuntimeError("boom")
    return q


SERVER = {"volumes": {"0": {"id": "root"}, "1": {"id": "extra"}}}


def test_volumes_are_deleted_after_terminate():
    q = queue(SERVER)
    with mock.patch.object(scw.time, "sleep"):
        q._terminate_server("srv", "job finished")
    q._compute_api.server_action.assert_called_once_with("srv", "terminate")
    deleted = [c.args[0] for c in q._storage_api.delete_volume.call_args_list]
    assert deleted == ["root", "extra"]
    q._storage_api.detach_volume.assert_not_called()


def test_delete_failure_only_warns():
    q = queue(SERVER)
    q._storage_api.delete_volume.side_effect = RuntimeError("busy")
    with mock.patch.object(scw.time, "sleep"):
        q._terminate_server("srv", "job finished")
    assert q.log.log.warning.called


def test_unreadable_server_still_terminates():
    q = queue(SERVER)
    q._compute_api.get_server.side_effect = RuntimeError("HTTP 500")
    q._terminate_server("srv", "job finished")
    q._compute_api.server_action.assert_called_once_with("srv", "terminate")
    q._storage_api.delete_volume.assert_not_called()


def test_failed_terminate_deletes_nothing():
    q = queue(SERVER, terminate_ok=False)
    q._terminate_server("srv", "job finished")
    q._storage_api.delete_volume.assert_not_called()
