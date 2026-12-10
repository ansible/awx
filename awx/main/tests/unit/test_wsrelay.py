"""Unit tests for the transport-agnostic wsrelay heartbeat handling."""

import asyncio
import json
import types
from unittest import mock

import pytest

from awx.main.wsrelay import HEARTBEAT_CHANNEL, WebSocketRelayManager


def make_manager(local_hostname="local-host"):
    # __init__ queries the database (Instance hostname); bypass it in unit
    # tests and set only the attributes the heartbeat handling touches.
    manager = WebSocketRelayManager.__new__(WebSocketRelayManager)
    manager.local_hostname = local_hostname
    manager.known_hosts = {}
    manager.relay_connections = {}
    manager.stats_mgr = mock.MagicMock()
    return manager


@pytest.mark.asyncio
async def test_bad_json_is_skipped():
    manager = make_manager()
    await manager.handle_heartbeat_message("not json")
    assert manager.known_hosts == {}


@pytest.mark.asyncio
async def test_online_registers_host():
    manager = make_manager()
    await manager.handle_heartbeat_message(json.dumps({"action": "online", "hostname": "web-two", "ip": "10.0.0.9"}))
    assert manager.known_hosts == {"web-two": "10.0.0.9"}


@pytest.mark.asyncio
async def test_online_missing_hostname_ip_is_skipped():
    manager = make_manager()
    await manager.handle_heartbeat_message(json.dumps({"action": "online", "hostname": None, "ip": None}))
    assert manager.known_hosts == {}
    manager.stats_mgr.delete_remote_host_stats.assert_not_called()


@pytest.mark.asyncio
async def test_same_host_heartbeat_is_skipped():
    manager = make_manager(local_hostname="local-host")
    await manager.handle_heartbeat_message(json.dumps({"action": "online", "hostname": "local-host", "ip": "10.0.0.1"}))
    assert manager.known_hosts == {}
    manager.stats_mgr.delete_remote_host_stats.assert_not_called()


@pytest.mark.asyncio
async def test_offline_cleans_up_host():
    manager = make_manager()
    manager.known_hosts["web-two"] = "10.0.0.9"
    finished = asyncio.get_running_loop().create_future()
    finished.set_result(None)
    manager.relay_connections["web-two"] = mock.MagicMock(async_task=finished)

    await manager.handle_heartbeat_message(json.dumps({"action": "offline", "hostname": "web-two", "ip": "10.0.0.9"}))

    assert "web-two" not in manager.known_hosts
    assert "web-two" not in manager.relay_connections
    manager.stats_mgr.delete_remote_host_stats.assert_called_once_with("web-two")


@pytest.mark.asyncio
async def test_handler_never_raises():
    """A failure inside bookkeeping is logged and absorbed (log-and-continue)."""
    manager = make_manager()
    manager.known_hosts["web-two"] = "10.0.0.9"
    manager.cleanup_offline_host = mock.AsyncMock(side_effect=Exception("bookkeeping exploded"))

    # Must not raise despite the offline-handling failure
    await manager.handle_heartbeat_message(json.dumps({"action": "offline", "hostname": "web-two", "ip": "10.0.0.9"}))

    manager.cleanup_offline_host.assert_awaited_once_with("web-two")


def make_broker_stub(snapshot, responded, suspected_stale):
    broker = mock.MagicMock()
    broker.probe = mock.AsyncMock(
        return_value={
            "snapshot": snapshot,
            "responded": responded,
            "suspected_stale": suspected_stale,
        }
    )
    broker.aretire = mock.AsyncMock()
    return broker


@pytest.mark.asyncio
async def test_probe_retires_only_stale_wsrelay_registrations():
    manager = make_manager()
    broker = make_broker_stub(
        snapshot=[
            {"instance_id": "a", "channels": ["web_ws_heartbeat"]},
            {"instance_id": "b", "channels": ["web_ws_heartbeat"]},
            {"instance_id": "c", "channels": ["tower_broadcast_all"]},
        ],
        responded=["b"],
        # "c" is suspected stale but never subscribed to the heartbeat
        # channel — it is the dispatch service's registration and must
        # not be retired by wsrelay's startup cleanup.
        suspected_stale=["a", "c"],
    )

    await manager.retire_stale_registrations(broker)

    broker.probe.assert_awaited_once()
    broker.aretire.assert_awaited_once_with(["a"])


@pytest.mark.asyncio
async def test_probe_retires_nothing_when_clean():
    manager = make_manager()
    broker = make_broker_stub(
        snapshot=[{"instance_id": "a", "channels": ["web_ws_heartbeat"]}],
        responded=["a"],
        suspected_stale=[],
    )

    await manager.retire_stale_registrations(broker)

    broker.aretire.assert_not_awaited()


def make_broker_with_generator(gen, name="aprocess_notify"):
    broker = mock.MagicMock()
    broker.aclose = mock.AsyncMock()
    setattr(broker, name, gen)
    return broker


@pytest.mark.asyncio
async def test_mssql_loop_processes_and_receives():
    manager = make_manager(local_hostname="local-host")
    broker = make_broker_with_generator(lambda: async_gen([(HEARTBEAT_CHANNEL, json.dumps({"action": "online", "hostname": "web-two", "ip": "10.0.0.9"}))]))

    task = asyncio.get_running_loop().create_task(manager.on_ws_heartbeat_mssql(broker))
    try:
        for _ in range(500):
            if "web-two" in manager.known_hosts:
                break
            await asyncio.sleep(0.01)
        assert manager.known_hosts == {"web-two": "10.0.0.9"}
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    broker.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_sigterm_sets_flag_and_cancels():
    manager = make_manager()

    async def idle():
        await asyncio.sleep(3600)

    manager.on_ws_heartbeat_task = asyncio.get_running_loop().create_task(idle())
    manager._handle_sigterm()
    assert manager._sigterm_received is True
    with pytest.raises(asyncio.CancelledError):
        await manager.on_ws_heartbeat_task


@pytest.mark.asyncio
async def test_sigterm_during_pending_registration():
    """SIGTERM before registration completes still retires/closes cleanly."""
    manager = make_manager()
    broker = make_broker_with_generator(lambda: async_gen([], pre_sleep=3600))

    task = asyncio.get_running_loop().create_task(manager.on_ws_heartbeat_mssql(broker))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    broker.aclose.assert_awaited_once()


async def async_gen(messages, pre_sleep=0):
    if pre_sleep:
        await asyncio.sleep(pre_sleep)
    for message in messages:
        yield message
    await asyncio.sleep(3600)


def test_publish_pg_keeps_notifier():
    """The PostgreSQL publish path keeps pg_bus_conn's semantics exactly:
    fresh connection per beacon in the loop, Django-connection reuse for
    the SIGTERM offline notice."""
    from awx.main.wsrelay import publish_ws_heartbeat

    with mock.patch("awx.main.wsrelay._is_mssql", return_value=False), mock.patch("awx.main.wsrelay.pg_bus_conn") as factory:
        conn = mock.MagicMock()
        factory.return_value.__enter__.return_value = conn

        publish_ws_heartbeat('{"beacon": 1}')

        factory.assert_called_once_with(new_connection=True)
        conn.notify.assert_called_once_with(HEARTBEAT_CHANNEL, '{"beacon": 1}')

        publish_ws_heartbeat('{"bye": 1}', new_connection=False)

        assert factory.call_args_list[-1] == mock.call(new_connection=False)
        conn.notify.assert_called_with(HEARTBEAT_CHANNEL, '{"bye": 1}')
        assert conn.notify.call_count == 2


def _stub_broker_module():
    module = types.ModuleType("dispatcherd.brokers.sqlserver")
    module.Broker = mock.MagicMock()
    return module


def test_publish_mssql_broadcasts_and_closes():
    """On SQL Server each beacon rides a short-lived publish-only broker;
    an empty recipient list (wsrelay restart window) is not an error."""
    import sys

    from awx.main.wsrelay import publish_ws_heartbeat

    module = _stub_broker_module()
    with (
        mock.patch("awx.main.wsrelay._is_mssql", return_value=True),
        mock.patch("ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string", return_value="Server=x;Database=y"),
        mock.patch.dict(sys.modules, {"dispatcherd.brokers.sqlserver": module}),
    ):
        broker = module.Broker.return_value
        broker.broadcast.return_value = []

        publish_ws_heartbeat('{"beacon": 1}')

        module.Broker.assert_called_once_with({"connection_string": "Server=x;Database=y"})
        broker.broadcast.assert_called_once_with(HEARTBEAT_CHANNEL, '{"beacon": 1}')
        broker.close.assert_called_once()


def test_publish_mssql_close_on_broadcast_error():
    import sys

    from awx.main.wsrelay import publish_ws_heartbeat

    module = _stub_broker_module()
    with (
        mock.patch("awx.main.wsrelay._is_mssql", return_value=True),
        mock.patch("ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string", return_value="Server=x;Database=y"),
        mock.patch.dict(sys.modules, {"dispatcherd.brokers.sqlserver": module}),
    ):
        broker = module.Broker.return_value
        broker.broadcast.side_effect = Exception("send failed")

        with pytest.raises(Exception, match="send failed"):
            publish_ws_heartbeat('{"beacon": 1}')

        broker.close.assert_called_once()
