import sys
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


@pytest.mark.skipif(connection.vendor == "microsoft", reason="non-mssql no-op path; on SQL Server the command provisions")
@pytest.mark.django_db
def test_non_mssql_does_not_import_dispatcherd_sqlserver():
    """The no-op path must never import the SQL Server broker stack (pyodbc is not a base dependency)."""
    sys.modules.pop("dispatcherd.brokers.sqlserver", None)
    sys.modules.pop("pyodbc", None)
    call_command("setup_service_broker")
    assert "dispatcherd.brokers.sqlserver" not in sys.modules
    assert "pyodbc" not in sys.modules


def test_provisions_on_mssql(monkeypatch):
    """On SQL Server the command takes the provisioning lock, applies database
    settings, installs dispatcherd's objects, and releases the lock."""
    fake = SimpleNamespace(vendor="microsoft", settings_dict={"NAME": "awx_test"})
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker.connections", {"default": fake})
    lock = mock.MagicMock()
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker._acquire_provisioning_lock", lock)
    apply_settings = mock.MagicMock()
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker._apply_database_settings", apply_settings)
    install = mock.MagicMock()
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker._install_dispatcherd_objects", install)
    grant = mock.MagicMock()
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker._grant_dispatcherd_runtime_role", grant)
    release = mock.MagicMock()
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker._release_provisioning_lock", release)

    messages = []
    provision_service_broker(stdout=messages.append)

    lock.assert_called_once_with(fake)
    apply_settings.assert_called_once_with(fake)
    install.assert_called_once_with("default")
    grant.assert_called_once_with(fake)
    release.assert_called_once_with(fake)
    assert any("Service Broker enabled" in m for m in messages)


def test_lock_released_when_provisioning_fails(monkeypatch):
    """A provisioning failure propagates (failing migrate, its contract) and
    still releases the session-owned lock."""
    fake = SimpleNamespace(vendor="microsoft", settings_dict={"NAME": "awx_test"})
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker.connections", {"default": fake})
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker._acquire_provisioning_lock", mock.MagicMock())
    monkeypatch.setattr(
        "awx.main.management.commands.setup_service_broker._apply_database_settings", mock.MagicMock(side_effect=RuntimeError("provisioning failed"))
    )
    release = mock.MagicMock()
    monkeypatch.setattr("awx.main.management.commands.setup_service_broker._release_provisioning_lock", release)

    with pytest.raises(RuntimeError, match="provisioning failed"):
        provision_service_broker(stdout=None)

    release.assert_called_once_with(fake)


def make_cursor(fetchone_results):
    """A cursor mock whose fetchone pops from a list of canned results."""
    cursor = mock.MagicMock()
    cursor.fetchone.side_effect = list(fetchone_results)
    return cursor


def make_mssql_connection(cursor):
    """A vendor-mocked connection whose cursor() yields the given cursor."""
    connection = mock.MagicMock()
    connection.vendor = "microsoft"
    connection.settings_dict = {"NAME": "awx_test"}
    connection.ops.quote_name = lambda name: f"[{name}]"
    connection.cursor.return_value.__enter__.return_value = cursor
    return connection


def test_apply_database_settings_only_alters_when_missing():
    """ENABLE_BROKER and READ_COMMITTED_SNAPSHOT run only when the precheck
    finds them missing — the ALTERs need exclusive access and kill sessions."""
    from awx.main.management.commands.setup_service_broker import _apply_database_settings

    cursor = make_cursor([(0, 0)])
    connection = make_mssql_connection(cursor)
    _apply_database_settings(connection)
    executed = [c.args[0] for c in cursor.execute.call_args_list]
    assert len(executed) == 3  # precheck + both ALTERs
    assert "ENABLE_BROKER" in executed[1]
    assert "READ_COMMITTED_SNAPSHOT" in executed[2]

    cursor = make_cursor([(1, 1)])
    connection = make_mssql_connection(cursor)
    _apply_database_settings(connection)
    executed = [c.args[0] for c in cursor.execute.call_args_list]
    assert len(executed) == 1  # precheck only


def test_acquire_lock_accepts_granted_after_wait():
    """sp_getapplock returns 0 (granted) or 1 (granted after waiting) — both
    success; only negative results raise."""
    from awx.main.management.commands.setup_service_broker import _acquire_provisioning_lock

    for result in (0, 1):
        cursor = make_cursor([(result,)])
        connection = make_mssql_connection(cursor)
        _acquire_provisioning_lock(connection)  # does not raise

    cursor = make_cursor([(-2,)])
    connection = make_mssql_connection(cursor)
    with pytest.raises(RuntimeError, match="sp_getapplock result -2"):
        _acquire_provisioning_lock(connection)


def test_release_lock_never_raises():
    from awx.main.management.commands.setup_service_broker import _release_provisioning_lock

    cursor = make_cursor([])
    connection = make_mssql_connection(cursor)
    cursor.execute.side_effect = Exception("release failed")
    _release_provisioning_lock(connection)  # logs, does not raise


def test_grant_role_skips_sysadmin_and_dbo():
    from awx.main.management.commands.setup_service_broker import _grant_dispatcherd_runtime_role

    # sysadmin session: no membership query, no grant
    cursor = make_cursor([("dbo", 1)])
    connection = make_mssql_connection(cursor)
    _grant_dispatcherd_runtime_role(connection)
    assert cursor.execute.call_count == 1  # the principal query only

    # non-sysadmin, but the dbo user: skipped before the membership query
    cursor = make_cursor([("dbo", 0)])
    connection = make_mssql_connection(cursor)
    _grant_dispatcherd_runtime_role(connection)
    assert cursor.execute.call_count == 1

    # regular principal, not yet a member: grant runs
    cursor = make_cursor([("awx_user", 0), None])
    connection = make_mssql_connection(cursor)
    _grant_dispatcherd_runtime_role(connection)
    executed = [c.args[0] if c.args else c.kwargs for c in cursor.execute.call_args_list]
    assert any("ADD MEMBER" in str(sql) for sql in executed)

    # regular principal, already a member: no grant
    cursor = make_cursor([("awx_user", 0), ("member_row",)])
    connection = make_mssql_connection(cursor)
    _grant_dispatcherd_runtime_role(connection)
    executed = [str(c.args) for c in cursor.execute.call_args_list]
    assert not any("ADD MEMBER" in sql for sql in executed)


def test_install_dispatcherd_objects_passes_connection_string(monkeypatch):
    """_install_dispatcherd_objects hands the broker the rendered ODBC
    connection string for the requested alias."""
    import awx.main.management.commands.setup_service_broker as cmd

    fake_broker = mock.MagicMock()
    fake_module = mock.MagicMock()
    fake_module.Broker = fake_broker
    monkeypatch.setitem(sys.modules, "dispatcherd.brokers.sqlserver", fake_module)
    monkeypatch.setattr(
        "ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string",
        lambda alias="default": f"SERVER=fake,{alias}",
    )

    cmd._install_dispatcherd_objects("other")

    fake_broker.setup_database.assert_called_once_with({"connection_string": "SERVER=fake,other"})
