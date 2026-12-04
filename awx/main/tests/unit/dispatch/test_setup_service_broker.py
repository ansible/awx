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


@requires_sqlserver_broker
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


@requires_sqlserver_broker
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
