import sys
from copy import deepcopy
from types import SimpleNamespace
from unittest import mock

import pytest
from django.conf import settings as django_settings
from django.test import override_settings

from awx.main.dispatch.config import get_dispatcherd_config, pyodbc_connection_from_config

MSSQL_ENGINE = "ansible_base.backends.mssql"


@pytest.fixture(autouse=True)
def no_db_worker_count(monkeypatch):
    """get_auto_max_workers queries settings that touch the database; pin it."""
    monkeypatch.setattr("awx.main.dispatch.config.get_auto_max_workers", lambda: 20)


@pytest.mark.filterwarnings("ignore:Overriding setting DATABASES:UserWarning")
def test_postgres_config_structure_is_unchanged(monkeypatch):
    """The pg_notify branch must stay byte-identical: same broker key, same
    connection factory, same channel list — only the broker selection changes.
    The engine is pinned so the test asserts the pg branch regardless of the
    backend the suite runs on."""
    sentinel = {"conninfo": "host=fake"}
    monkeypatch.setattr("awx.main.dispatch.config.get_pg_notify_params", lambda: sentinel)

    databases = deepcopy(django_settings.DATABASES)
    databases["default"]["ENGINE"] = "django.db.backends.postgresql"
    with override_settings(DATABASES=databases):
        config = get_dispatcherd_config(for_service=True, mock_publish=False)

    assert set(config["brokers"]) == {"pg_notify"}
    assert config["publish"] == {"default_broker": "pg_notify"}
    broker = config["brokers"]["pg_notify"]
    assert broker["config"] == sentinel
    assert broker["sync_connection_factory"] == "ansible_base.lib.utils.db.psycopg_connection_from_django"
    assert broker["default_publish_channel"] == django_settings.CLUSTER_HOST_ID
    assert broker["channels"] == ['tower_broadcast_all', 'tower_settings_change', django_settings.CLUSTER_HOST_ID]
    # everything outside the broker selection is untouched
    assert config["worker"] == {"worker_cls": "awx.main.dispatch.worker.dispatcherd.AWXTaskWorker"}
    assert config["service"]["process_manager_cls"] == "ForkServerManager"
    assert set(config["producers"]) == {"ScheduledProducer", "OnStartProducer", "ControlProducer"}


@pytest.mark.django_db
@pytest.mark.filterwarnings("ignore:Overriding setting DATABASES:UserWarning")
def test_mssql_selects_sql_server_broker():
    databases = deepcopy(django_settings.DATABASES)
    databases["default"].update(
        {
            "ENGINE": MSSQL_ENGINE,
            "NAME": "awx",
            "USER": "sa",
            "PASSWORD": "YourStrong!Passw0rd",
            "HOST": "mssql",
            "PORT": 1433,
            "OPTIONS": {"driver": "ODBC Driver 18 for SQL Server"},
        }
    )

    with override_settings(DATABASES=databases):
        config = get_dispatcherd_config(for_service=True, mock_publish=False)

    assert "pg_notify" not in config["brokers"]
    assert config["publish"] == {"default_broker": "sqlserver"}
    broker = config["brokers"]["sqlserver"]
    assert broker["sync_connection_factory"] == "awx.main.dispatch.config.pyodbc_connection_from_config"
    assert broker["default_publish_channel"] == django_settings.CLUSTER_HOST_ID
    assert broker["channels"] == ['tower_broadcast_all', 'tower_settings_change', django_settings.CLUSTER_HOST_ID]
    conn_string = broker["config"]["connection_string"]
    assert "SERVER=mssql,1433" in conn_string
    assert "DATABASE=awx" in conn_string
    assert "DRIVER={ODBC Driver 18 for SQL Server}" in conn_string
    # service/worker/producer sections are vendor-independent
    assert config["worker"] == {"worker_cls": "awx.main.dispatch.worker.dispatcherd.AWXTaskWorker"}
    assert set(config["producers"]) == {"ScheduledProducer", "OnStartProducer", "ControlProducer"}


@pytest.mark.django_db
@pytest.mark.filterwarnings("ignore:Overriding setting DATABASES:UserWarning")
def test_mssql_selection_ignores_mock_publish():
    """mock_publish=True keeps the noop broker regardless of engine: tests on
    any vendor must never get a real broker from app initialization."""
    databases = deepcopy(django_settings.DATABASES)
    databases["default"]["ENGINE"] = MSSQL_ENGINE

    with override_settings(DATABASES=databases):
        config = get_dispatcherd_config(for_service=False, mock_publish=True)

    assert set(config["brokers"]) == {"dispatcherd.testing.brokers.noop"}


def test_pyodbc_connection_from_config_rejects_non_mssql(monkeypatch):
    from django.db import connections

    monkeypatch.setattr(connections["default"], "vendor", "postgresql", raising=False)
    with pytest.raises(TypeError, match="requires mssql-django"):
        pyodbc_connection_from_config()


def test_apps_ready_uses_real_broker_on_mssql(monkeypatch):
    """microsoft joins postgresql in getting the real broker at app startup;
    sqlite (and other vendors) keep the mock so tests never publish for real."""
    import awx.main.apps as apps_module

    seen = {}

    def fake_get_dispatcherd_config(**kwargs):
        seen.update(kwargs)
        return {"version": 2}

    monkeypatch.setattr("awx.main.dispatch.config.get_dispatcherd_config", fake_get_dispatcherd_config)
    monkeypatch.setattr(apps_module, "dispatcher_setup", lambda config: None)

    for vendor, expect_mock in (("microsoft", False), ("postgresql", False), ("sqlite", True)):
        seen.clear()
        monkeypatch.setattr(apps_module, "connection", SimpleNamespace(vendor=vendor))
        apps_module.MainConfig.configure_dispatcherd(apps_module.MainConfig)
        # the real-broker path passes no kwargs; the mock path passes mock_publish=True
        assert seen == ({"mock_publish": True} if expect_mock else {}), f"vendor={vendor}"


def test_pyodbc_connection_from_config_success_path(monkeypatch):
    """The factory returns Django's connection after the thread-safety and
    transaction checks, for either configured driver."""
    import awx.main.dispatch.config as config_module

    class FakeDriverConnection:
        pass

    fake_pyodbc = mock.MagicMock()
    fake_pyodbc.Connection = FakeDriverConnection
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc)
    fake_wrapper = mock.MagicMock()
    fake_wrapper.vendor = "microsoft"
    fake_wrapper.connection = FakeDriverConnection()
    monkeypatch.setattr(config_module, "connections", {"default": fake_wrapper})

    returned = config_module.pyodbc_connection_from_config()
    fake_wrapper.validate_thread_sharing.assert_called_once()
    fake_wrapper.ensure_connection.assert_called_once()
    fake_wrapper.validate_no_broken_transaction.assert_called_once()
    assert returned is fake_wrapper.connection


def test_pyodbc_connection_from_config_accepts_mssql_python_driver(monkeypatch):
    """mssql_python is the driver the mssql test (and default deployment)
    settings configure — the factory must accept its Connection type even
    where pyodbc is absent, pinning the import against upstream renames."""
    import awx.main.dispatch.config as config_module

    class FakeMssqlPythonConnection:
        pass

    fake_mssql_python = SimpleNamespace(Connection=FakeMssqlPythonConnection)
    monkeypatch.setitem(sys.modules, "mssql_python", fake_mssql_python)
    # pyodbc may or may not be importable in the test environment; force the
    # mssql_python-only arm either way.
    monkeypatch.setitem(sys.modules, "pyodbc", None)
    fake_wrapper = mock.MagicMock()
    fake_wrapper.vendor = "microsoft"
    fake_wrapper.connection = FakeMssqlPythonConnection()
    monkeypatch.setattr(config_module, "connections", {"default": fake_wrapper})

    assert config_module.pyodbc_connection_from_config() is fake_wrapper.connection


def test_pyodbc_connection_from_config_rejects_foreign_connection(monkeypatch):
    """A connection that is neither pyodbc's nor mssql_python's must raise
    rather than hand dispatcherd a connection it cannot use."""
    import awx.main.dispatch.config as config_module

    class NotAConnection:
        pass

    for pyodbc_present in (False, True):
        if pyodbc_present:
            monkeypatch.setitem(sys.modules, "pyodbc", SimpleNamespace(Connection=NotAConnection))
        else:
            monkeypatch.setitem(sys.modules, "pyodbc", None)
        monkeypatch.delitem(sys.modules, "mssql_python", raising=False)
        fake_wrapper = mock.MagicMock()
        fake_wrapper.vendor = "microsoft"
        fake_wrapper.connection = object()  # not any accepted driver type
        monkeypatch.setattr(config_module, "connections", {"default": fake_wrapper})

        with pytest.raises(TypeError, match="pyodbc or mssql_python driver"):
            config_module.pyodbc_connection_from_config()
