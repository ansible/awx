from typing import TYPE_CHECKING

from django.conf import settings
from django.db import connections

if TYPE_CHECKING:
    import pyodbc

from ansible_base.lib.utils.db import get_pg_notify_params
from awx.main.dispatch import get_task_queuename
from awx.main.utils.common import get_auto_max_workers

MSSQL_ENGINE = "ansible_base.backends.mssql"


def pyodbc_connection_from_config(using: str = "default", **kwargs) -> "pyodbc.Connection":
    """Return Django's underlying pyodbc connection for dispatcherd sql_server publishing.

    The sql_server broker calls its sync_connection_factory with the broker
    config as kwargs, which are intentionally ignored: Django owns this
    connection's credentials, autocommit, timeout and transaction state. This
    mirrors dispatcherd's documented Django publishing pattern and matches the
    PostgreSQL broker's factory (which also returns Django's live connection):
    a message published inside a Django transaction is delivered on commit,
    and a rollback retracts it, instead of being sent immediately on a
    separate autocommit connection.

    The query timeout stays whatever Django/mssql-django configured —
    deliberately matching the pg_notify factory rather than dispatcherd's own
    connect(), which sets 35s on connections it owns.

    ``pyodbc`` is imported here, not at module scope, so PostgreSQL-only
    environments (no unixODBC) can load the dispatch config without it.
    """
    database = connections[using]
    if database.vendor != "microsoft":
        # checked before any connection work and before importing pyodbc, so
        # PostgreSQL-only environments (no unixODBC) get the clear error
        # instead of a database connection or ModuleNotFoundError
        raise TypeError("sql_server publishing requires mssql-django with its pyodbc driver")
    database.validate_thread_sharing()
    database.ensure_connection()
    database.validate_no_broken_transaction()
    # mssql-django may be configured with either driver; both are DB-API
    # connections Django owns, which is what transactional publishing needs.
    accepted = ()
    try:
        import pyodbc

        accepted = accepted + (pyodbc.Connection,)
    except ImportError:  # pragma: no cover - pyodbc absent on PG-only envs
        pass
    try:
        from mssql_python import Connection as MssqlPythonConnection

        accepted = accepted + (MssqlPythonConnection,)
    except ImportError:  # pragma: no cover - mssql_python absent on PG-only envs
        pass
    if not isinstance(database.connection, accepted):
        raise TypeError("sql_server publishing requires mssql-django with its pyodbc or mssql_python driver")
    return database.connection


def get_dispatcherd_config(for_service: bool = False, mock_publish: bool = False) -> dict:
    """Return a dictionary config for dispatcherd

    Parameters:
    for_service: if True, include dynamic options needed for running the dispatcher service
      this will require database access, you should delay evaluation until after app setup
    mock_publish: if True, use mock values that don't require database access
      this is used during tests to avoid database queries during app initialization
    """
    # When mock_publish=True (e.g., during tests), use a default value to avoid
    # database access in get_auto_max_workers() which queries settings.IS_K8S
    if mock_publish:
        max_workers = 20  # Reasonable default for tests
    else:
        max_workers = get_auto_max_workers()

    config = {
        "version": 2,
        "service": {
            "pool_kwargs": {
                "min_workers": settings.DISPATCHER_MIN_WORKERS,
                "max_workers": max_workers,
                # This must be less than max_workers to make sense, which is usually 4
                # With reserve of 1, after a burst of tasks, load needs to down to 4-1=3
                # before we return to min_workers
                "scaledown_reserve": 1,
                "worker_max_lifetime_seconds": settings.WORKER_MAX_LIFETIME_SECONDS,
            },
            "main_kwargs": {"node_id": settings.CLUSTER_HOST_ID},
            "process_manager_cls": "ForkServerManager",
            "process_manager_kwargs": {"preload_modules": ['awx.main.dispatch.prefork']},
        },
        "brokers": {},
        "publish": {},
        "worker": {"worker_cls": "awx.main.dispatch.worker.dispatcherd.AWXTaskWorker"},
    }

    if mock_publish:
        config["brokers"]["dispatcherd.testing.brokers.noop"] = {}
        config["publish"]["default_broker"] = "dispatcherd.testing.brokers.noop"
    elif settings.DATABASES["default"]["ENGINE"] == MSSQL_ENGINE:
        # The broker dict key is the module name under dispatcherd.brokers
        # (like pg_notify), so it must match the sqlserver module exactly.
        from ansible_base.lib.mssql.notify import get_sql_server_notify_conn_string

        config["brokers"]["sqlserver"] = {
            "config": {"connection_string": get_sql_server_notify_conn_string()},
            "sync_connection_factory": "awx.main.dispatch.config.pyodbc_connection_from_config",
            "default_publish_channel": settings.CLUSTER_HOST_ID,  # used for debugging commands
        }
        config["publish"]["default_broker"] = "sqlserver"
    else:
        config["brokers"]["pg_notify"] = {
            "config": get_pg_notify_params(),
            "sync_connection_factory": "ansible_base.lib.utils.db.psycopg_connection_from_django",
            "default_publish_channel": settings.CLUSTER_HOST_ID,  # used for debugging commands
        }
        config["publish"]["default_broker"] = "pg_notify"

    if for_service:
        config["producers"] = {
            "ScheduledProducer": {"task_schedule": settings.DISPATCHER_SCHEDULE},
            "OnStartProducer": {"task_list": {"awx.main.tasks.system.dispatch_startup": {}}},
            "ControlProducer": {},
        }

        broker_name = "sqlserver" if settings.DATABASES["default"]["ENGINE"] == MSSQL_ENGINE else "pg_notify"
        config["brokers"][broker_name]["channels"] = ['tower_broadcast_all', 'tower_settings_change', get_task_queuename()]
        metrics_cfg = settings.METRICS_SUBSYSTEM_CONFIG.get('server', {}).get(settings.METRICS_SERVICE_DISPATCHER)
        if metrics_cfg:
            config["service"]["metrics_kwargs"] = {
                "host": metrics_cfg.get("host", "localhost"),
                "port": metrics_cfg.get("port", 8015),
            }

    return config
