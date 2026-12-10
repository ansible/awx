"""Live round-trip through dispatcherd's SQL Server Service Broker.

Runs against a provisioned SQL Server test database; skipped on other
backends. Uses AWX's generated connection settings to publish and receive a
message on a test channel. Does not exercise the publisher factory inside a
running dispatcherd service.
"""

import json
import uuid

import pytest
from django.db import connection, transaction

from awx.main.dispatch.config import get_dispatcherd_config, pyodbc_connection_from_config

# dispatcherd's sqlserver broker imports pyodbc/aioodbc at its module scope, so
# the collect-time skip checks must run before that import (the awx imports
# above carry no driver dependencies and can stay at the top of the file).
pytest.importorskip("pyodbc", exc_type=ImportError)
pytest.importorskip("aioodbc")
from dispatcherd.brokers.sqlserver import Broker  # noqa: E402


@pytest.fixture(scope="module")
def broker_config():
    return get_dispatcherd_config()["brokers"]["sqlserver"]["config"]


@pytest.mark.skipif(connection.vendor != "microsoft", reason="SQL Server Service Broker round-trip only")
@pytest.mark.django_db
def test_sqlserver_broker_round_trip(broker_config):
    """Publish on tower_broadcast_all-style channels and receive on a
    registered listener — the mechanism settings-change propagation rides."""
    channel = f"smoke_{uuid.uuid4().hex}"

    # wait_timeout_ms caps every _receive() wait (dispatcherd clamps the
    # per-call argument to it), so it must carry the full receive budget:
    # 100ms would turn the 15s waits below into polls that flake under load.
    listener = Broker(broker_config, channels=[channel], wait_timeout_ms=15000)
    publisher = Broker(broker_config)
    try:
        listener.register()
        payload = json.dumps({"smoke": True})
        assert len(publisher.broadcast(channel, payload)) == 1
        received = listener._receive(15000)
        assert received == (channel, payload)
        assert listener._receive(200) is None
    finally:
        listener.close()
        publisher.close()


@pytest.mark.skipif(connection.vendor != "microsoft", reason="SQL Server Service Broker round-trip only")
@pytest.mark.django_db(transaction=True)
def test_sqlserver_publish_through_awx_factory_is_transactional(broker_config):
    """The configured publisher factory returns Django's connection:
    publish-on-commit, rollback-retracts — the property task dispatch
    relies on for transactional correctness."""
    channel = f"txn_{uuid.uuid4().hex}"

    listener = Broker(broker_config, channels=[channel], wait_timeout_ms=15000)
    listener.register()
    try:
        # A short-lived broker borrowing Django's live connection, exactly as
        # dispatcherd's documented Django publishing pattern prescribes.
        publisher = Broker(broker_config, sync_connection=pyodbc_connection_from_config())
        try:
            with transaction.atomic():
                publisher.broadcast(channel, json.dumps({"txn": "commit"}))
                # The listener is on its own connection: the uncommitted
                # queue row must not be visible to it.
                assert listener._receive(300) is None
        finally:
            publisher.close()  # does not close Django's connection
        received = listener._receive(15000)
        assert received == (channel, json.dumps({"txn": "commit"}))

        rollback_publisher = Broker(broker_config, sync_connection=pyodbc_connection_from_config())
        try:
            with transaction.atomic():
                rollback_publisher.broadcast(channel, json.dumps({"txn": "rollback"}))
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        finally:
            rollback_publisher.close()
        # Nothing from the rolled-back transaction may arrive.
        assert listener._receive(300) is None
    finally:
        listener.close()
