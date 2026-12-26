"""Unit tests for the transport-agnostic wsrelay heartbeat handling."""

import asyncio
import json
import signal
import sys
import types
from unittest import mock

import pytest

from awx.main.wsrelay import HEARTBEAT_CHANNEL, WebSocketRelayManager
from awx.main.wsrelay import publish_ws_heartbeat
from awx.main.management.commands.run_ws_heartbeat import Command
from awx.main.management.commands import run_ws_heartbeat as cmd_module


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
    the default rides Django's persistent connection (pg_bus_conn's own
    default, and what the old beacon loop used every beat); the kwarg
    exists for parity with pg_bus_conn."""

    with mock.patch("awx.main.wsrelay._is_mssql", return_value=False), mock.patch("awx.main.wsrelay.pg_bus_conn") as factory:
        conn = mock.MagicMock()
        factory.return_value.__enter__.return_value = conn

        publish_ws_heartbeat('{"beacon": 1}')

        factory.assert_called_once_with(new_connection=False)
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

    module = _stub_broker_module()
    with (
        mock.patch("awx.main.wsrelay._is_mssql", return_value=True),
        mock.patch("awx.main.wsrelay.get_sql_server_notify_conn_string", return_value="Server=x;Database=y"),
        mock.patch.dict(sys.modules, {"dispatcherd.brokers.sqlserver": module}),
    ):
        broker = module.Broker.return_value
        broker.broadcast.return_value = []

        publish_ws_heartbeat('{"beacon": 1}')

        module.Broker.assert_called_once_with({"connection_string": "Server=x;Database=y"})
        broker.broadcast.assert_called_once_with(HEARTBEAT_CHANNEL, '{"beacon": 1}')
        broker.close.assert_called_once()


def test_publish_mssql_close_on_broadcast_error():

    module = _stub_broker_module()
    with (
        mock.patch("awx.main.wsrelay._is_mssql", return_value=True),
        mock.patch("awx.main.wsrelay.get_sql_server_notify_conn_string", return_value="Server=x;Database=y"),
        mock.patch.dict(sys.modules, {"dispatcherd.brokers.sqlserver": module}),
    ):
        broker = module.Broker.return_value
        broker.broadcast.side_effect = Exception("send failed")

        with pytest.raises(Exception, match="send failed"):
            publish_ws_heartbeat('{"beacon": 1}')

        broker.close.assert_called_once()


@pytest.mark.asyncio
async def test_run_mssql_branch_wires_and_returns_gracefully_on_sigterm():
    """run()'s mssql branch, end to end on a stubbed broker: stale-registration
    reaping before registration, receive task created, SIGTERM handler
    installed, and a clean return (not an exception) when the handler fires —
    the process-exit contract that avoids the 10s crash-delay sleep."""
    manager = make_manager("local-web")
    manager.retire_stale_registrations = mock.AsyncMock()

    module = _stub_broker_module()
    broker = module.Broker.return_value

    broker.aprocess_notify = lambda: async_gen([])
    broker.aclose = mock.AsyncMock()

    with (
        mock.patch("awx.main.wsrelay._is_mssql", return_value=True),
        mock.patch("awx.main.wsrelay.RelayWebsocketStatsManager"),
        mock.patch("awx.main.wsrelay.get_sql_server_notify_conn_string", return_value="Server=x;Database=y"),
        mock.patch.dict(sys.modules, {"dispatcherd.brokers.sqlserver": module}),
        mock.patch("django.conf.settings.BROADCAST_WEBSOCKET_NEW_INSTANCE_POLL_RATE_SECONDS", 0.01),
    ):
        run_task = asyncio.get_running_loop().create_task(manager.run())
        try:
            for _ in range(500):
                if module.Broker.call_count:
                    break
                await asyncio.sleep(0.01)
            module.Broker.assert_called_once()
            config = module.Broker.call_args[0][0]
            assert config == {"connection_string": "Server=x;Database=y"}
            assert module.Broker.call_args[1]["channels"] == [HEARTBEAT_CHANNEL]
            assert module.Broker.call_args[1]["node_id"] == "local-web-wsrelay"

            for _ in range(500):
                if manager.retire_stale_registrations.await_count:
                    break
                await asyncio.sleep(0.01)
            manager.retire_stale_registrations.assert_awaited_once_with(broker)

            for _ in range(500):
                if manager.on_ws_heartbeat_task and not manager.on_ws_heartbeat_task.done():
                    break
                await asyncio.sleep(0.01)
            assert manager.on_ws_heartbeat_task is not None

            # The SIGTERM handler was installed on the running loop; removing
            # it both asserts installation and cleans up before loop teardown.
            assert asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM) is True

            manager._handle_sigterm()
            async with asyncio.timeout(5):
                await run_task  # graceful return, no exception
        finally:
            if not run_task.done():
                run_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await run_task
        broker.aclose.assert_awaited_once()


def test_run_ws_heartbeat_payload_shape():

    with mock.patch("django.conf.settings.CLUSTER_HOST_ID", "web-node-a"):
        payload = json.loads(Command().construct_payload())
    assert payload["hostname"] == "web-node-a"
    assert payload["action"] == "online"
    assert "ip" in payload


def test_run_ws_heartbeat_sigterm_publishes_offline_and_exits():

    with (
        mock.patch("awx.main.management.commands.run_ws_heartbeat.publish_ws_heartbeat") as publish,
        mock.patch("django.conf.settings.CLUSTER_HOST_ID", "web-node-a"),
    ):
        with pytest.raises(SystemExit) as exc:
            Command().notify_listener_and_exit()
        assert exc.value.code == 0
        publish.assert_called_once()
        assert publish.call_args[1] == {"new_connection": False}
        assert json.loads(publish.call_args[0][0])["action"] == "offline"


def test_run_ws_heartbeat_loop_publishes_online_each_cycle():

    class EvalErr(Exception):
        pass

    with (
        mock.patch("awx.main.management.commands.run_ws_heartbeat.publish_ws_heartbeat") as publish,
        mock.patch("django.conf.settings.CLUSTER_HOST_ID", "web-node-a"),
        mock.patch("awx.main.management.commands.run_ws_heartbeat.time.sleep", side_effect=[None, EvalErr("stop the loop")]),
    ):
        with pytest.raises(EvalErr):
            Command().do_heartbeat_loop()
    assert publish.call_count == 2
    for call in publish.call_args_list:
        assert json.loads(call[0][0])["action"] == "online"


@pytest.mark.asyncio
async def test_run_pg_branch_connects_listener_and_returns_on_sigterm():
    """run()'s PostgreSQL else-branch: builds the listener connection from
    settings, starts the heartbeat task, and returns gracefully when the
    SIGTERM flag is set (the shared done-check contract with the mssql
    branch)."""
    manager = make_manager("local-web")
    manager.on_ws_heartbeat = mock.AsyncMock()

    with (
        # Pin the PG branch on every backend: unpinned, run() would take the
        # real mssql branch under the mssql test settings and open a live
        # Service Broker connection (the mssql branch has its own test).
        mock.patch("awx.main.wsrelay._is_mssql", return_value=False),
        mock.patch("awx.main.wsrelay.psycopg.AsyncConnection", **{"connect.return_value.set_autocommit": mock.AsyncMock()}) as ac,
        mock.patch("awx.main.wsrelay.RelayWebsocketStatsManager"),
        mock.patch("django.conf.settings.BROADCAST_WEBSOCKET_NEW_INSTANCE_POLL_RATE_SECONDS", 0.01),
    ):
        ac.connect = mock.AsyncMock()
        run_task = asyncio.get_running_loop().create_task(manager.run())
        for _ in range(500):
            if ac.connect.await_count:
                break
            await asyncio.sleep(0.01)
        ac.connect.assert_awaited_once()

        manager._sigterm_received = True
        async with asyncio.timeout(5):
            await run_task  # graceful return, no exception

    # the heartbeat task was created around the patched receiver and is
    # cancelled by run()'s return without needing to complete


@pytest.mark.asyncio
async def test_on_ws_heartbeat_pg_loop_filters_and_delegates():
    """The PostgreSQL LISTEN loop delegates valid payloads and warns on
    malformed ones without dying (channel filter + empty payload)."""
    manager = make_manager("local-host")
    manager.handle_heartbeat_message = mock.AsyncMock()

    good = mock.MagicMock(payload='{"action": "online"}', channel=HEARTBEAT_CHANNEL)
    wrong_channel = mock.MagicMock(payload='{"action": "online"}', channel='other')
    empty = mock.MagicMock(payload='', channel=HEARTBEAT_CHANNEL)

    async def notifies():
        for item in (good, empty, wrong_channel, None):
            yield item

    conn = mock.MagicMock()
    conn.execute = mock.AsyncMock()
    conn.notifies = mock.MagicMock(return_value=notifies())

    await manager.on_ws_heartbeat(conn)

    conn.execute.assert_awaited_once_with(f"LISTEN {HEARTBEAT_CHANNEL}")
    manager.handle_heartbeat_message.assert_awaited_once_with('{"action": "online"}')


def test_run_ws_heartbeat_handle_registers_signals_and_starts_loop():

    with mock.patch.object(cmd_module, "signal") as sig, mock.patch.object(Command, "do_heartbeat_loop") as loop:
        Command().handle()
    assert loop.call_count == 1
    assert sig.signal.call_count == 2
    assert {c.args[0] for c in sig.signal.call_args_list} == {sig.SIGTERM, sig.SIGINT}


@pytest.mark.asyncio
async def test_sigterm_during_offline_cleanup_exits_and_closes_broker():
    """Alan's reproduction: SIGTERM landing while the heartbeat task is
    awaiting offline-host cleanup must stop the receive loop and close the
    broker. The old `except CancelledError: pass` in cleanup_offline_host
    swallowed the heartbeat task's own cancellation, so the loop kept
    receiving and the broker registration outlived the process."""
    manager = make_manager("local-web")
    manager.stats_mgr = mock.MagicMock()

    # a peer relay connection whose child task lingers: cleanup_offline_host
    # parks in `await asyncio.wait_for(conn.async_task, timeout=10)` on it
    class StubConnection:
        connected = True
        remote_host = "10.1.1.1"

        def __init__(self):
            self.async_task = asyncio.get_running_loop().create_task(asyncio.sleep(3600))

        def cancel(self):
            pass

    manager.relay_connections["other-web"] = StubConnection()
    manager.known_hosts["other-web"] = "10.1.1.1"

    offline = json.dumps({"action": "offline", "hostname": "other-web", "ip": "10.1.1.1"})
    # a second beacon: if the loop wrongly survives SIGTERM, it gets consumed
    online = json.dumps({"action": "online", "hostname": "web-two", "ip": "10.0.0.9"})

    cleanup_started = asyncio.Event()
    original_cleanup = manager.cleanup_offline_host

    async def tracked_cleanup(hostname):
        cleanup_started.set()
        await original_cleanup(hostname)

    manager.cleanup_offline_host = tracked_cleanup

    module = _stub_broker_module()
    with (
        mock.patch("awx.main.wsrelay._is_mssql", return_value=True),
        mock.patch("awx.main.wsrelay.RelayWebsocketStatsManager"),
        mock.patch("awx.main.wsrelay.get_sql_server_notify_conn_string", return_value="Server=x;Database=y"),
        mock.patch.dict(sys.modules, {"dispatcherd.brokers.sqlserver": module}),
        mock.patch("django.conf.settings.BROADCAST_WEBSOCKET_NEW_INSTANCE_POLL_RATE_SECONDS", 0.01),
    ):
        broker = module.Broker.return_value
        broker.probe = mock.AsyncMock(return_value={"snapshot": [], "suspected_stale": ()})
        broker.aprocess_notify = lambda: async_gen([(HEARTBEAT_CHANNEL, offline), (HEARTBEAT_CHANNEL, online)])
        broker.aclose = mock.AsyncMock()

        run_task = asyncio.get_running_loop().create_task(manager.run())
        await asyncio.wait_for(cleanup_started.wait(), 5)

        # SIGTERM lands mid-cleanup, while the heartbeat task is parked in
        # wait_for on the lingering child connection
        manager._handle_sigterm()
        await asyncio.sleep(0.1)

        # the receive loop must be dead: the second beacon was never consumed
        assert "web-two" not in manager.known_hosts

        async with asyncio.timeout(5):
            await run_task  # graceful return, no exception

        assert broker.aclose.called
        assert manager.on_ws_heartbeat_task.done()
