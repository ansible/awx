import json
import logging
import asyncio
import signal
from typing import Dict
from copy import deepcopy

import ipaddress

import aiohttp
from aiohttp import client_exceptions
import redis

from channels.layers import get_channel_layer

from django.conf import settings
from django.apps import apps
from django.db import connections

import psycopg

from awx.main.analytics.broadcast_websocket import (
    RelayWebsocketStats,
    RelayWebsocketStatsManager,
)
from ansible_base.lib.mssql.notify import get_sql_server_notify_conn_string
from awx.main.dispatch import pg_bus_conn

logger = logging.getLogger('awx.main.wsrelay')

HEARTBEAT_CHANNEL = "web_ws_heartbeat"

# The channel is a module constant, never user input; the statement is
# built once here so the execute call site carries no formatting.
LISTEN_HEARTBEAT_SQL = f"LISTEN {HEARTBEAT_CHANNEL}"  # NOSONAR: constant channel name, not user input


def _is_mssql() -> bool:
    # DAB's vendor detection; kept behind a local name so tests can patch
    # the wsrelay branch choice without touching the default connection.
    from ansible_base.lib.mssql.vendor import is_mssql

    return is_mssql(connections["default"])


def publish_ws_heartbeat(payload: str, *, new_connection: bool = False) -> None:
    """Publish a web_ws_heartbeat beacon on the configured database vendor.

    PostgreSQL keeps the pg_notify path and its connection semantics
    exactly: the beacon rides Django's persistent connection —
    ``pg_bus_conn``'s own default and what the old beacon loop used
    every beat — and the same connection serves the SIGTERM offline
    notice. ``new_connection`` exists for parity with ``pg_bus_conn``.

    On SQL Server there is no raw NOTIFY transport — the channel only exists as
    dispatcherd registrations — so each beacon rides a short-lived
    publish-only broker with no registration (which is what makes it
    usable from the SIGTERM handler). Publishing on a broker-owned
    autocommit connection is the deliberate divergence from the task
    dispatch publisher's Django-connection factory: the beacon is outside
    transactions today on PostgreSQL and needs no publish-on-commit
    semantics. An empty recipient list during a wsrelay restart window
    drops the beacon — the same loss profile as pg_notify with no
    attached listener, and benign for a repeating beacon.
    """
    if _is_mssql():
        # Broker stays function-local (unlike the DAB helper above, which is
        # dependency-free and imported at module scope): this module imports
        # pyodbc/aioodbc, which PG-only environments do not install.
        from dispatcherd.brokers.sqlserver import Broker

        broker = Broker({"connection_string": get_sql_server_notify_conn_string()})
        try:
            broker.broadcast(HEARTBEAT_CHANNEL, payload)
        finally:
            broker.close()
    else:
        with pg_bus_conn(new_connection=new_connection) as conn:
            conn.notify(HEARTBEAT_CHANNEL, payload)


def wrap_broadcast_msg(group, message: str):
    # TODO: Maybe wrap as "group","message" so that we don't need to
    # encode/decode as json.
    return dict(group=group, message=message)


def get_local_host():
    Instance = apps.get_model('main', 'Instance')
    return Instance.objects.my_hostname()


class WebsocketRelayConnection:
    def __init__(
        self,
        name,
        stats: RelayWebsocketStats,
        remote_host: str,
        remote_port: int = settings.BROADCAST_WEBSOCKET_PORT,
        protocol: str = settings.BROADCAST_WEBSOCKET_PROTOCOL,
        verify_ssl: bool = settings.BROADCAST_WEBSOCKET_VERIFY_CERT,
    ):
        self.name = name
        self.stats = stats
        self.remote_host = remote_host
        self.remote_port = remote_port
        self.protocol = protocol
        self.verify_ssl = verify_ssl
        self.channel_layer = None
        self.producers = dict()
        self.connected = False

    async def run_loop(self, websocket: aiohttp.ClientWebSocketResponse):
        raise RuntimeError("Implement me")

    async def connect(self):
        from awx.main.consumers import WebsocketSecretAuthHelper  # noqa

        logger.debug(f"Connection attempt from {self.name} to {self.remote_host}")

        '''
        Can not put get_channel_layer() in the init code because it is in the init
        path of channel layers i.e. RedisChannelLayer() calls our init code.
        '''
        if not self.channel_layer:
            self.channel_layer = get_channel_layer()

        # figure out if what we have is an ipaddress, IPv6 Addresses must have brackets added for uri
        uri_hostname = self.remote_host
        try:
            # Throws ValueError if self.remote_host is a hostname like example.com, not an IPv4 or IPv6 ip address
            if isinstance(ipaddress.ip_address(uri_hostname), ipaddress.IPv6Address):
                uri_hostname = f"[{uri_hostname}]"
        except ValueError:
            pass

        uri = f"{self.protocol}://{uri_hostname}:{self.remote_port}/websocket/relay/"
        timeout = aiohttp.ClientTimeout(total=10)

        secret_val = WebsocketSecretAuthHelper.construct_secret()
        try:
            async with aiohttp.ClientSession(headers={'secret': secret_val}, timeout=timeout) as session:
                async with session.ws_connect(uri, ssl=self.verify_ssl, heartbeat=20) as websocket:
                    logger.info(f"Connection from {self.name} to {self.remote_host} established.")
                    self.stats.record_connection_established()
                    self.connected = True
                    await self.run_connection(websocket)
        except asyncio.CancelledError:
            # TODO: Check if connected and disconnect
            # Possibly use run_until_complete() if disconnect is async
            logger.warning(f"Connection from {self.name} to {self.remote_host} canceled.")
        except client_exceptions.ClientConnectorError as e:
            logger.warning(f"Connection from {self.name} to {self.remote_host} failed: '{e}'.", exc_info=True)
        except asyncio.TimeoutError:
            logger.warning(f"Connection from {self.name} to {self.remote_host} timed out.")
        except Exception as e:
            # Early on, this is our canary. I'm not sure what exceptions we can really encounter.
            logger.warning(f"Connection from {self.name} to {self.remote_host} failed for unknown reason: '{e}'.", exc_info=True)
        else:
            logger.debug(f"Connection from {self.name} to {self.remote_host} lost, but no exception was raised.")
        finally:
            self.connected = False
            self.stats.record_connection_lost()

    def start(self):
        self.async_task = asyncio.get_running_loop().create_task(
            self.connect(),
            name=f"WebsocketRelayConnection.connect.{self.name}",
        )
        return self.async_task

    def cancel(self):
        self.async_task.cancel()

    async def run_connection(self, websocket: aiohttp.ClientWebSocketResponse):
        # create a dedicated subsystem metric producer to handle local subsystem
        # metrics messages
        # the "metrics" group is not subscribed to in the typical fashion, so we
        # just explicitly create it
        producer = asyncio.get_running_loop().create_task(
            self.run_producer("metrics", websocket, "metrics"),
            name="WebsocketRelayConnection.run_producer.metrics",
        )
        self.producers["metrics"] = {"task": producer, "subscriptions": {"metrics"}}
        async for msg in websocket:
            self.stats.record_message_received()

            if msg.type == aiohttp.WSMsgType.ERROR:
                break
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    payload = json.loads(msg.data)
                except json.JSONDecodeError:
                    logmsg = "Failed to decode message from web node"
                    if logger.isEnabledFor(logging.DEBUG):
                        logmsg = "{} {}".format(logmsg, msg.data)
                    logger.warning(logmsg)
                    continue

            if payload.get("type") == "consumer.subscribe":
                for group in payload['groups']:
                    name = f"{self.remote_host}-{group}"
                    origin_channel = payload['origin_channel']
                    if not self.producers.get(name):
                        producer = asyncio.get_running_loop().create_task(
                            self.run_producer(name, websocket, group),
                            name=f"WebsocketRelayConnection.run_producer.{name}",
                        )
                        self.producers[name] = {"task": producer, "subscriptions": {origin_channel}}
                        logger.debug(f"Producer {name} started.")
                    else:
                        self.producers[name]["subscriptions"].add(origin_channel)
                        logger.debug(f"Connection from {self.name} to {self.remote_host} added subscription to {group}.")

            if payload.get("type") == "consumer.unsubscribe":
                for group in payload['groups']:
                    name = f"{self.remote_host}-{group}"
                    origin_channel = payload['origin_channel']
                    try:
                        self.producers[name]["subscriptions"].remove(origin_channel)
                        logger.debug(f"Unsubscribed {origin_channel} from {name}")
                    except KeyError:
                        logger.warning(f"Producer {name} not found.")

    async def run_producer(self, name, websocket, group):
        try:
            logger.info(f"Starting producer for {name}")

            consumer_channel = await self.channel_layer.new_channel()
            await self.channel_layer.group_add(group, consumer_channel)
            logger.debug(f"Producer {name} added to group {group} and is now awaiting messages.")

            while True:
                try:
                    msg = await asyncio.wait_for(self.channel_layer.receive(consumer_channel), timeout=10)
                    if not msg.get("needs_relay"):
                        # This is added in by emit_channel_notification(). It prevents us from looping
                        # in the event that we are sharing a redis with a web instance. We'll see the
                        # message once (it'll have needs_relay=True), we'll delete that, and then forward
                        # the message along. The web instance will add it back to the same channels group,
                        # but it won't have needs_relay=True, so we'll ignore it.
                        continue

                    # We need to copy the message because we're going to delete the needs_relay key
                    # and we don't want to modify the original message because other producers may
                    # still need to act on it. It seems weird, but it's necessary.
                    msg = dict(msg)
                    del msg["needs_relay"]
                except asyncio.TimeoutError:
                    current_subscriptions = self.producers[name]["subscriptions"]
                    if len(current_subscriptions) == 0:
                        logger.info(f"Producer {name} has no subscribers, shutting down.")
                        return

                    continue
                except redis.exceptions.ConnectionError:
                    logger.info(f"Producer {name} lost connection to Redis, shutting down.")
                    return

                await websocket.send_json(wrap_broadcast_msg(group, msg))
        except ConnectionResetError:
            # This can be hit when a web node is scaling down and we try to write to it.
            # There's really nothing to do in this case and it's a fairly typical thing to happen.
            # We'll log it as debug, but it's not really a problem.
            logger.debug(f"Producer {name} connection reset.")
            pass
        except Exception:
            # Note, this is very intentional and important since we do not otherwise
            # ever check the result of this future. Without this line you will not see an error if
            # something goes wrong in here.
            logger.exception(f"Event relay producer {name} crashed")
        finally:
            await self.channel_layer.group_discard(group, consumer_channel)
            del self.producers[name]


class WebSocketRelayManager(object):
    def __init__(self):
        self.local_hostname = get_local_host()
        self.relay_connections = dict()
        # hostname -> ip
        self.known_hosts: Dict[str, str] = dict()

    async def handle_heartbeat_message(self, message: str):
        """Process one raw heartbeat payload — vendor-agnostic.

        Both transports feed this the payload unchanged; it never raises:
        a bad payload or a bookkeeping failure is logged and absorbed so
        the receive loop outlives any single malformed beacon.
        """
        try:
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                logmsg = "Failed to decode message from ws_heartbeat channel"
                if logger.isEnabledFor(logging.DEBUG):
                    logmsg = "{} {}".format(logmsg, message)
                logger.warning(logmsg)
                return

            # Skip if the message comes from the same host we are running on
            # In this case, we'll be sharing a redis, no need to relay.
            if payload.get("hostname") == self.local_hostname:
                hostname = payload.get("hostname")
                logger.debug(f"Received a heartbeat request for {hostname}. Skipping as we use redis for local host.")
                return

            action = payload.get("action")

            if action in ("online", "offline"):
                hostname = payload.get("hostname")
                ip = payload.get("ip") or hostname  # try back to hostname if ip isn't supplied
                if ip is None:
                    logger.warning(f"Received invalid {action} ws_heartbeat, missing hostname and ip: {payload}")
                    return
                logger.debug(f"Web host {hostname} ({ip}) {action} heartbeat received.")

            if action == "online":
                self.known_hosts[hostname] = ip
            elif action == "offline":
                await self.cleanup_offline_host(hostname)
        except Exception as e:
            # This catch-all is the same as the one above. asyncio will eat the exception
            # but we want to know about it.
            logger.exception(f"ws_heartbeat handling exception: {e}")

    async def on_ws_heartbeat_mssql(self, broker):
        """Receive registered Service Broker heartbeats until the task is cancelled.

        aprocess_notify registers (self-check handshake included) and its
        own cleanup retires the dialog on generator exit; the aclose here is
        the idempotent second line of defense, and also drops the publisher
        pool and executor. Failure contract matches the PostgreSQL loop: a
        broker ConnectionError (severed listener, ended conversation,
        self-check timeout) propagates, the process exits and supervisord
        restarts it with a fresh dialog.
        """
        try:
            async for channel, message in broker.aprocess_notify():
                await self.handle_heartbeat_message(message)
        finally:
            await broker.aclose()

    async def on_ws_heartbeat(self, conn):
        await conn.execute(LISTEN_HEARTBEAT_SQL)
        async for notif in conn.notifies():
            if notif is None:
                continue
            if not notif.payload or notif.channel != HEARTBEAT_CHANNEL:
                logger.warning(f"Unexpected channel or missing payload. {notif.channel}, {notif.payload}")
                continue
            await self.handle_heartbeat_message(notif.payload)

    async def retire_stale_registrations(self, broker):
        """Retire registrations left behind by dead wsrelays.

        A SIGKILL'd wsrelay leaves its Service Broker registration; the
        database cannot know the process died, so every heartbeat keeps
        accumulating queue rows for it indefinitely — dispatcherd ships no
        auto-reaper. Probing here is safe for this channel specifically:
        heartbeats recur every few seconds and every broker receive path
        auto-answers probe envelopes, so a live wsrelay always responds;
        non-response means dead.

        Retirements are filtered to rows subscribed to the heartbeat
        channel so the dispatch service's own registrations can never be
        touched, and this runs before our own `aprocess_notify` starts, so
        it cannot retire itself. Accepted residual: a peer wsrelay that is
        mid-registration when a probe closes can be retired — its receive
        loop then raises ConnectionError, the process exits and supervisord
        restarts it clean.
        """
        result = await broker.probe(timeout=5.0)
        stale = [
            row['instance_id']
            for row in result.get('snapshot', [])
            if HEARTBEAT_CHANNEL in (row.get('channels') or []) and row['instance_id'] in result.get('suspected_stale', ())
        ]
        if stale:
            logger.info(f"Retiring stale ws_heartbeat registrations: {stale}")
            await broker.aretire(stale)

    async def cleanup_offline_host(self, hostname):
        """
        Given a hostname, try to cancel its task/connection and remove it from
        the list of hosts we know about.
        If the host isn't in the list, assume that it was already deleted and
        don't error.
        """
        if hostname in self.relay_connections:
            self.relay_connections[hostname].cancel()

            # Wait for the task to actually run its cancel/completion logic
            # otherwise it might get GC'd too early when we del it below.
            # Being GC'd too early could generate a scary message in logs:
            # "Task was destroyed but it is pending!"
            try:
                await asyncio.wait_for(self.relay_connections[hostname].async_task, timeout=10)
            except asyncio.TimeoutError:
                logger.warning(f"Tried to cancel relay connection for {hostname} but it timed out during cleanup.")
            except asyncio.CancelledError:
                # This handler serves the child task's cancellation (the
                # connection task was already cancelled by the time we got
                # here). If THIS task is the one being cancelled (SIGTERM
                # reached _handle_sigterm while we were awaiting cleanup),
                # the cancellation must propagate or the receive loop keeps
                # running and the broker registration outlives the process.
                if asyncio.current_task().cancelling():
                    raise
                # Otherwise the child task was already canceled by the time
                # we got here; nothing to do.

            del self.relay_connections[hostname]

        if hostname in self.known_hosts:
            del self.known_hosts[hostname]

        try:
            self.stats_mgr.delete_remote_host_stats(hostname)
        except KeyError:
            pass

    def _handle_sigterm(self):
        """Clean-shutdown hook (SQL Server only): retire then let run() return.

        Cancelling the heartbeat task collapses the broker async-generator,
        whose cleanup retires this wsrelay's Service Broker registration —
        without it, every supervisord restart leaks one registration
        (Python's default SIGTERM death runs no finally blocks).
        """
        self._sigterm_received = True
        self.on_ws_heartbeat_task.cancel()

    async def run(self):
        self.stats_mgr = RelayWebsocketStatsManager(self.local_hostname)
        self.stats_mgr.start()

        if _is_mssql():
            # function-local: dispatcherd's sqlserver module imports
            # pyodbc/aioodbc, which PG-only environments do not install.
            from dispatcherd.brokers.sqlserver import Broker

            broker = Broker(
                {"connection_string": get_sql_server_notify_conn_string()},
                channels=[HEARTBEAT_CHANNEL],
                wait_timeout_ms=1000,
                node_id=f"{self.local_hostname}-wsrelay",
            )
            # Reap registrations left by previous unclean exits before this
            # process registers itself (retire_stale_registrations never
            # sees its own dialog — it runs before aprocess_notify starts).
            await self.retire_stale_registrations(broker)
            on_ws_heartbeat_task = asyncio.get_running_loop().create_task(
                self.on_ws_heartbeat_mssql(broker),
                name="WebSocketRelayManager.on_ws_heartbeat",
            )
            self.on_ws_heartbeat_task = on_ws_heartbeat_task
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, self._handle_sigterm)
        else:
            database_conf = deepcopy(settings.DATABASES['default'])
            database_conf['OPTIONS'] = deepcopy(database_conf.get('OPTIONS', {}))

            for k, v in settings.LISTENER_DATABASES.get('default', {}).items():
                if k != 'OPTIONS':
                    database_conf[k] = v
            for k, v in settings.LISTENER_DATABASES.get('default', {}).get('OPTIONS', {}).items():
                database_conf['OPTIONS'][k] = v

            if 'PASSWORD' in database_conf:
                database_conf['OPTIONS']['password'] = database_conf.pop('PASSWORD')

            async_conn = await psycopg.AsyncConnection.connect(
                dbname=database_conf['NAME'],
                host=database_conf['HOST'],
                user=database_conf['USER'],
                port=database_conf['PORT'],
                **database_conf.get("OPTIONS", {}),
            )

            await async_conn.set_autocommit(True)
            on_ws_heartbeat_task = asyncio.get_running_loop().create_task(
                self.on_ws_heartbeat(async_conn),
                name="WebSocketRelayManager.on_ws_heartbeat",
            )

        # Establishes a websocket connection to /websocket/relay on all API servers
        while True:
            if on_ws_heartbeat_task.done():
                if getattr(self, "_sigterm_received", False):
                    # Supervisor asked us to stop; return so the command
                    # exits promptly instead of sleeping in the crash path.
                    return
                raise Exception("on_ws_heartbeat_task has exited")

            future_remote_hosts = self.known_hosts.keys()
            current_remote_hosts = self.relay_connections.keys()
            deleted_remote_hosts = set(current_remote_hosts) - set(future_remote_hosts)
            new_remote_hosts = set(future_remote_hosts) - set(current_remote_hosts)

            # This loop handles if we get an advertisement from a host we already know about but
            # the advertisement has a different IP than we are currently connected to.
            for hostname, address in self.known_hosts.items():
                if hostname not in self.relay_connections:
                    # We've picked up a new hostname that we don't know about yet.
                    continue

                if address != self.relay_connections[hostname].remote_host:
                    deleted_remote_hosts.add(hostname)
                    new_remote_hosts.add(hostname)

            # Delete any hosts with closed connections
            for hostname, relay_conn in self.relay_connections.items():
                if not relay_conn.connected:
                    deleted_remote_hosts.add(hostname)

            if deleted_remote_hosts:
                logger.info(f"Removing {deleted_remote_hosts} from websocket broadcast list")
                await asyncio.gather(*[self.cleanup_offline_host(h) for h in deleted_remote_hosts])

            if new_remote_hosts:
                logger.info(f"Adding {new_remote_hosts} to websocket broadcast list")

            for h in new_remote_hosts:
                stats = self.stats_mgr.new_remote_host_stats(h)
                relay_connection = WebsocketRelayConnection(name=self.local_hostname, stats=stats, remote_host=self.known_hosts[h])
                relay_connection.start()
                self.relay_connections[h] = relay_connection

            await asyncio.sleep(settings.BROADCAST_WEBSOCKET_NEW_INSTANCE_POLL_RATE_SECONDS)
