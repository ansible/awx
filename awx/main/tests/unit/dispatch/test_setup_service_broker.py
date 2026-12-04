from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.management import call_command
from django.db import connection

from awx.main.management.commands.setup_service_broker import provision_service_broker

try:
    import dispatcherd.brokers.sqlserver  # noqa: F401

    sqlserver_broker_available = True
except ImportError:
    sqlserver_broker_available = False

requires_sqlserver_broker = pytest.mark.skipif(
    not sqlserver_broker_available, reason='dispatcherd[sqlserver] is installed only in the mssql requirements layer'
)


@pytest.mark.skipif(connection.vendor == "microsoft", reason="non-mssql no-op path; on SQL Server the command provisions")
@pytest.mark.django_db
def test_setup_service_broker_noop_on_non_mssql(capsys):
    """On sqlite/PostgreSQL the command logs and does nothing (vendor guard)."""
    call_command("setup_service_broker")
    assert "not required" in capsys.readouterr().out


def make_fake_mssql_connection(already_enabled=True):
    """A vendor-mocked connection whose cursor reports the database state."""
    cursor = mock.MagicMock()
    cursor.fetchone.return_value = (1, 1) if already_enabled else (0, 0)
    fake = SimpleNamespace(
        vendor="microsoft",
        settings_dict={"NAME": "awx_test"},
        ops=SimpleNamespace(quote_name=lambda name: f"[{name}]"),
        cursor=mock.MagicMock(),
    )
    fake.cursor.return_value.__enter__.return_value = cursor
    return fake, cursor


@requires_sqlserver_broker
def test_provisions_on_mssql(monkeypatch):
    """On SQL Server the command enables Service Broker state and installs
    dispatcherd's runtime objects via Broker.setup_database."""
    fake, cursor = make_fake_mssql_connection(already_enabled=False)
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker.connections", {"default": fake})
    setup_database = mock.MagicMock()
    monkeypatch.setattr("dispatcherd.brokers.sqlserver.Broker.setup_database", setup_database)
    monkeypatch.setattr(
        "ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string",
        lambda alias="default": "SERVER=fake",
    )

    messages = []
    provision_service_broker(stdout=messages.append)

    executed = [c.args[0] for c in cursor.execute.call_args_list]
    assert any("ENABLE_BROKER" in sql for sql in executed)
    assert any("READ_COMMITTED_SNAPSHOT" in sql for sql in executed)
    setup_database.assert_called_once_with({"connection_string": "SERVER=fake"})
    assert any("Service Broker enabled" in m for m in messages)


@requires_sqlserver_broker
def test_rerun_on_provisioned_database_is_a_noop(monkeypatch):
    """A second invocation against an already-provisioned database issues no
    ALTER statements (they need exclusive access and kill sessions); only the
    state SELECT runs, and Broker.setup_database re-runs by its own
    idempotence contract."""
    fake, cursor = make_fake_mssql_connection(already_enabled=True)
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker.connections", {"default": fake})
    setup_database = mock.MagicMock()
    monkeypatch.setattr("dispatcherd.brokers.sqlserver.Broker.setup_database", setup_database)
    monkeypatch.setattr(
        "ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string",
        lambda alias="default": "SERVER=fake",
    )

    provision_service_broker(stdout=lambda message: None)

    executed = [c.args[0] for c in cursor.execute.call_args_list]
    assert not any("ALTER DATABASE" in sql for sql in executed)
    setup_database.assert_called_once_with({"connection_string": "SERVER=fake"})


@requires_sqlserver_broker
def test_skips_role_grant_for_sysadmin(monkeypatch):
    """The sa login maps to dbo and already holds every permission; the role
    grant must not run (its membership query returns a row)."""
    fake, cursor = make_fake_mssql_connection(already_enabled=True)
    # USER_NAME() -> 'dbo', IS_SRVROLEMEMBER('sysadmin') -> 1
    cursor.fetchone.side_effect = [(1, 1), ("dbo", 1)]
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker.connections", {"default": fake})
    monkeypatch.setattr("dispatcherd.brokers.sqlserver.Broker.setup_database", mock.MagicMock())
    monkeypatch.setattr(
        "ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string",
        lambda alias="default": "SERVER=fake",
    )

    provision_service_broker(stdout=lambda message: None)

    executed = [c.args[0] for c in cursor.execute.call_args_list]
    assert not any("ADD MEMBER" in sql for sql in executed)
