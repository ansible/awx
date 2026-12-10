"""Provision the SQL Server Service Broker objects dispatcherd's sql_server broker needs.

dispatcherd deliberately never provisions itself ("Starting dispatcherd or
publishing a task never runs setup automatically"), so its runtime objects
must be installed before dispatcherd starts. Provisioning is a no-op on
non-SQL Server backends, and a provisioning failure propagates to the
caller.

The database login that runs migrations must own the database or hold
``db_owner`` on it — the same login serves the long-running application in
both deployment paths, matching the PostgreSQL model where the application
user owns its database.
"""

import logging

from django.core.management.base import BaseCommand
from django.db import connections

logger = logging.getLogger('awx.main.management.commands.setup_service_broker')

# dispatcherd's runtime role: membership grants EXECUTE on its procedures and
# SEND/RECEIVE on its queue.
_DISPATCHERD_RUNTIME_ROLE = "dispatcherd_runtime"

# The database owner maps to the fixed 'dbo' user. SQL Server refuses to add
# special principals like dbo to a role, and dbo already holds every
# permission in the database — the role-membership grant must skip it.
_DBO_PRINCIPAL = "dbo"

_ROLE_MEMBERSHIP_SQL = (
    "SELECT DP1.name "
    "FROM sys.database_role_members DRM "
    "JOIN sys.database_principals DP1 ON DRM.role_principal_id = DP1.principal_id "
    "JOIN sys.database_principals DP2 ON DRM.member_principal_id = DP2.principal_id "
    "WHERE DP1.name = %s AND DP2.name = %s"
)

# Only ALTER what is not already set — see _apply_database_settings for why.
_DATABASE_SETTINGS_PRECHECK_SQL = "SELECT is_broker_enabled, is_read_committed_snapshot_on FROM sys.databases WHERE database_id = DB_ID()"
# Identifiers come from Django settings, quoted via quote_name; DDL cannot be
# parameterized. WITH ROLLBACK IMMEDIATE terminates other sessions in the
# database — see _apply_database_settings.
_ENABLE_BROKER_SQL = "ALTER DATABASE {database} SET ENABLE_BROKER WITH ROLLBACK IMMEDIATE"
_SET_READ_COMMITTED_SNAPSHOT_SQL = "ALTER DATABASE {database} SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE"

# Resolves the database user the connection's login maps to (e.g. the 'sa'
# login maps to 'dbo') and whether the login is a sysadmin.
_CURRENT_PRINCIPAL_SQL = "SELECT USER_NAME(), IS_SRVROLEMEMBER('sysadmin')"
_ADD_ROLE_MEMBER_SQL = "ALTER ROLE {role} ADD MEMBER {member}"

# Serialize concurrent provisioning (e.g. several Operator pods whose init
# containers run migrate at the same time). The resource name is distinct
# from dispatcherd's internal 'dispatcherd_setup' lock, which
# Broker.setup_database takes on its own connection — sharing the name
# would self-deadlock. A pod waiting on this lock while another pod runs the
# first-time ALTER DATABASE ... WITH ROLLBACK IMMEDIATE can have its session
# terminated; its migrate fails and self-heals on restart — an accepted
# residual carried over from the gateway design.
SERVICE_BROKER_LOCK_RESOURCE = "awx_service_broker_provision"
SERVICE_BROKER_LOCK_TIMEOUT_MS = 300_000
SERVICE_BROKER_LOCK_MODE = "Exclusive"
# Session-owned: the lock survives transaction boundaries and is released by
# the explicit sp_releaseapplock, or by the session ending.
SERVICE_BROKER_LOCK_OWNER = "Session"

_ACQUIRE_LOCK_SQL = (
    "DECLARE @lock_result int; EXEC @lock_result = sys.sp_getapplock @Resource=%s, @LockMode=%s, @LockOwner=%s, @LockTimeout=%s; SELECT @lock_result"
)
_RELEASE_LOCK_SQL = "EXEC sys.sp_releaseapplock @Resource=%s, @LockOwner=%s"


def _emit(stdout, message: str) -> None:
    """Send an informational message to ``stdout`` when given, else to the logger."""
    if stdout is not None:
        stdout(message)
    else:
        logger.info(message)


def _acquire_provisioning_lock(connection) -> None:
    """Take the Service Broker provisioning lock, or raise.

    ``sp_getapplock`` reports its outcome as the procedure's *return value*
    rather than a result set, so the SQL captures it into a variable and
    SELECTs it back. Return codes: 0 = granted, 1 = granted after waiting
    (both success); negative = failure — -1 request timeout, -2 canceled,
    -3 chosen as deadlock victim, -999 parameter or other error. Hence the
    ``< 0`` check: it must not become ``!= 0``, which would reject the
    granted-after-waiting success.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            _ACQUIRE_LOCK_SQL,
            [SERVICE_BROKER_LOCK_RESOURCE, SERVICE_BROKER_LOCK_MODE, SERVICE_BROKER_LOCK_OWNER, SERVICE_BROKER_LOCK_TIMEOUT_MS],
        )
        row = cursor.fetchone()
        # No result row at all (driver quirk) — treat like a failed acquisition.
        lock_result = row[0] if row is not None else -1
        if lock_result < 0:
            raise RuntimeError(f"Could not acquire the Service Broker provisioning lock (sp_getapplock result {lock_result}).")


def _release_provisioning_lock(connection) -> None:
    """Release the provisioning lock; never raise.

    A release failure only logs — it must not mask the original provisioning
    error, and the session ending releases a session-owned lock anyway.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute(_RELEASE_LOCK_SQL, [SERVICE_BROKER_LOCK_RESOURCE, SERVICE_BROKER_LOCK_OWNER])
    except Exception:  # noqa: BLE001 - never mask the original provisioning error; session end releases the lock
        logger.warning("Could not release the Service Broker provisioning lock; it is released with the session.", exc_info=True)


def provision_service_broker(using: str = "default", stdout=None) -> None:
    """Enable Service Broker and install dispatcherd's runtime objects.

    Idempotent: enabling an already-enabled database and re-running
    ``Broker.setup_database`` are both safe. Uses the credentials of the
    selected Django database alias, so they must carry the rights for the
    statements above (in practice ownership of, or ``db_owner`` on, the
    database); dev/test environments that run as ``sa`` need no extra
    configuration. A provisioning failure propagates and fails ``migrate``,
    exactly like a failed migration. Principals that already hold every
    database permission (sysadmin sessions, the ``dbo`` user) are not added
    to ``dispatcherd_runtime``.
    """
    connection = connections[using]
    if connection.vendor != "microsoft":
        _emit(stdout, "Service Broker setup is not required for this database backend; skipping.")
        return

    _acquire_provisioning_lock(connection)

    try:
        _apply_database_settings(connection)
        _install_dispatcherd_objects(using)
        _grant_dispatcherd_runtime_role(connection)
    finally:
        _release_provisioning_lock(connection)

    _emit(stdout, f"Service Broker enabled and dispatcherd runtime objects installed for database {connection.settings_dict['NAME']}.")


def _apply_database_settings(connection) -> None:
    """Enable Service Broker and READ_COMMITTED_SNAPSHOT when missing.

    Both statements need exclusive access and terminate open sessions
    (including other AWX nodes and test workers), so they run only when
    the pre-check finds the setting missing — a re-run against an
    already-provisioned database must be a no-op. READ_COMMITTED_SNAPSHOT
    matters because SQL Server's default READ COMMITTED blocks readers
    behind writers, unlike PostgreSQL's MVCC — without it, requests can
    hang behind concurrent writes under heavy load.
    """
    db_name = connection.settings_dict["NAME"]
    with connection.cursor() as cursor:
        cursor.execute(_DATABASE_SETTINGS_PRECHECK_SQL)
        broker_enabled, rcsi_enabled = cursor.fetchone()
        if not broker_enabled:
            cursor.execute(_ENABLE_BROKER_SQL.format(database=connection.ops.quote_name(db_name)))  # NOSONAR
        if not rcsi_enabled:
            cursor.execute(_SET_READ_COMMITTED_SNAPSHOT_SQL.format(database=connection.ops.quote_name(db_name)))  # NOSONAR


def _install_dispatcherd_objects(using: str) -> None:
    """Install dispatcherd's version-matched runtime objects on this database."""
    from ansible_base.lib.mssql.notify import get_sql_server_notify_conn_string
    from dispatcherd.brokers.sqlserver import Broker

    Broker.setup_database({"connection_string": get_sql_server_notify_conn_string(alias=using)})


def _grant_dispatcherd_runtime_role(connection) -> None:
    """Add the current database principal to dispatcherd's runtime role.

    Principals that already hold every permission in the database are
    skipped: sysadmin sessions and the ``dbo`` user a database owner maps
    to. The two checks deliberately overlap — a sysadmin session's
    USER_NAME() is ``dbo`` anyway — both are kept so the intent stays
    explicit and EXECUTE AS contexts are covered.
    """
    with connection.cursor() as cursor:
        cursor.execute(_CURRENT_PRINCIPAL_SQL)
        db_principal, is_sysadmin = cursor.fetchone()
    if not is_sysadmin and db_principal != _DBO_PRINCIPAL:
        with connection.cursor() as cursor:
            cursor.execute(_ROLE_MEMBERSHIP_SQL, [_DISPATCHERD_RUNTIME_ROLE, db_principal])
            if cursor.fetchone() is None:
                cursor.execute(_ADD_ROLE_MEMBER_SQL.format(role=_DISPATCHERD_RUNTIME_ROLE, member=connection.ops.quote_name(db_principal)))  # NOSONAR


class Command(BaseCommand):
    help = "Provision SQL Server Service Broker objects for dispatcherd (no-op on other backends)"

    def handle(self, *args, **options):
        provision_service_broker(stdout=self.stdout.write)
