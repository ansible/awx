"""ws heartbeat producer/consumer round-trip through the real Service Broker.

Runs against a provisioned SQL Server test database; skipped on other
backends. Publisher and wsrelay consumer land in one change, so this proves
the pair end-to-end: publish_ws_heartbeat -> dispatcherd fan-out ->
on_ws_heartbeat_mssql -> handle_heartbeat_message bookkeeping.
"""

import asyncio
import json
from unittest import mock

import pytest
from django.db import connection

from ansible_base.lib.mssql.notify import get_sql_server_notify_conn_string

from awx.main.wsrelay import HEARTBEAT_CHANNEL, WebSocketRelayManager, publish_ws_heartbeat

# dispatcherd's sqlserver broker imports pyodbc/aioodbc at its module scope,
# so the collect-time skip checks must run before that import; the awx
# imports above carry no driver dependencies and can stay at the top.
pytest.importorskip("pyodbc", exc_type=ImportError)
pytest.importorskip("aioodbc")
from dispatcherd.brokers.sqlserver import Broker  # noqa: E402

requires_mssql = pytest.mark.skipif(connection.vendor != "microsoft", reason="SQL Server Service Broker round-trip only")


def make_manager(local_hostname):
    manager = WebSocketRelayManager.__new__(WebSocketRelayManager)
    manager.local_hostname = local_hostname
    manager.known_hosts = {}
    manager.relay_connections = {}
    manager.stats_mgr = mock.MagicMock()
    return manager


def make_listener_broker(node_id):
    """The same construction run()'s mssql branch performs."""
    return Broker(
        {"connection_string": get_sql_server_notify_conn_string()},
        channels=[HEARTBEAT_CHANNEL],
        wait_timeout_ms=1000,
        node_id=node_id,
    )


async def start_consumer(manager, node_id):
    """Retire stale predecessors, start the receive loop, and wait until its
    registration is visible so the first beacon cannot fall in the
    restart-window dropout."""
    broker = make_listener_broker(node_id)
    await manager.retire_stale_registrations(broker)
    task = asyncio.get_running_loop().create_task(manager.on_ws_heartbeat_mssql(broker))
    publisher = Broker({"connection_string": get_sql_server_notify_conn_string()})
    try:
        async with asyncio.timeout(15):
            while not publisher.snapshot(HEARTBEAT_CHANNEL):
                await asyncio.sleep(0.1)
    finally:
        publisher.close()
    return task, broker


async def stop_consumer(task, snapshot_checks=True):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    if snapshot_checks:
        publisher = Broker({"connection_string": get_sql_server_notify_conn_string()})
        try:
            # The cancelled loop retires its registration: nothing stays subscribed
            assert not publisher.snapshot(HEARTBEAT_CHANNEL)
        finally:
            publisher.close()


@requires_mssql
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_wsheartbeat_round_trip():
    manager = make_manager("local-web")
    task, broker = await start_consumer(manager, "wsheartbeat-roundtrip-test")

    try:
        publish_ws_heartbeat(json.dumps({"action": "online", "hostname": "remote-web", "ip": "10.9.9.9"}))

        async with asyncio.timeout(15):
            while "remote-web" not in manager.known_hosts:
                await asyncio.sleep(0.05)
        assert manager.known_hosts["remote-web"] == "10.9.9.9"

        # A beacon from our own host must not add us: same host shares redis.
        publish_ws_heartbeat(json.dumps({"action": "online", "hostname": "local-web", "ip": "10.1.1.1"}))
        await asyncio.sleep(1)
        assert "local-web" not in manager.known_hosts
    finally:
        await stop_consumer(task)


@requires_mssql
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_offline_reaches_relay_cleanup():
    manager = make_manager("local-web")
    manager.known_hosts["remote-web"] = "10.9.9.9"
    finished = asyncio.get_running_loop().create_future()
    finished.set_result(None)
    manager.relay_connections["remote-web"] = mock.MagicMock(async_task=finished)

    task, broker = await start_consumer(manager, "wsheartbeat-offline-test")

    try:
        publish_ws_heartbeat(json.dumps({"action": "offline", "hostname": "remote-web", "ip": "10.9.9.9"}))

        async with asyncio.timeout(15):
            while "remote-web" in manager.known_hosts:
                await asyncio.sleep(0.05)
        assert "remote-web" not in manager.relay_connections
        manager.stats_mgr.delete_remote_host_stats.assert_called_once_with("remote-web")
    finally:
        await stop_consumer(task)
