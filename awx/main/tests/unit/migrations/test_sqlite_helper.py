from types import SimpleNamespace

from django.db import migrations as django_migrations

from awx.main.migrations import _sqlite_helper as dbawaremigrations


def make_schema_editor(vendor):
    return SimpleNamespace(connection=SimpleNamespace(vendor=vendor))


def run_forwards(op, vendor):
    captured = {}

    def fake_super_forwards(self, app_label, schema_editor, from_state, to_state):
        captured['sql'] = op.sql

    # Patch the parent class's database_forwards to capture the SQL the helper selected
    original = django_migrations.operations.special.RunSQL.database_forwards
    django_migrations.operations.special.RunSQL.database_forwards = fake_super_forwards
    try:
        op.database_forwards('main', make_schema_editor(vendor), None, None)
    finally:
        django_migrations.operations.special.RunSQL.database_forwards = original
    return captured['sql']


def test_mssql_override_wins_on_microsoft():
    op = dbawaremigrations.RunSQL(
        sql="postgres-sql",
        sqlite_sql="sqlite-sql",
        mssql_sql="mssql-sql",
    )
    assert run_forwards(op, 'microsoft') == 'mssql-sql'


def test_mssql_falls_back_to_sqlite_branch_without_override():
    op = dbawaremigrations.RunSQL(
        sql="postgres-sql",
        sqlite_sql="sqlite-sql",
    )
    assert run_forwards(op, 'microsoft') == 'sqlite-sql'


def test_mssql_override_ignored_on_postgres():
    op = dbawaremigrations.RunSQL(
        sql="postgres-sql",
        sqlite_sql="sqlite-sql",
        mssql_sql="mssql-sql",
    )
    assert run_forwards(op, 'postgresql') == 'postgres-sql'


def test_sqlite_unchanged_with_override_present():
    op = dbawaremigrations.RunSQL(
        sql="postgres-sql",
        sqlite_sql="sqlite-sql",
        mssql_sql="mssql-sql",
    )
    assert run_forwards(op, 'sqlite') == 'sqlite-sql'


def run_python_forwards(op, vendor):
    captured = {}

    def fake_super_forwards(self, app_label, schema_editor, from_state, to_state):
        captured['code'] = op.code

    original = django_migrations.operations.special.RunPython.database_forwards
    django_migrations.operations.special.RunPython.database_forwards = fake_super_forwards
    try:
        op.database_forwards('main', make_schema_editor(vendor), None, None)
    finally:
        django_migrations.operations.special.RunPython.database_forwards = original
    return captured['code']


def pg_code(apps, schema_editor):
    return None


def sqlite_code(apps, schema_editor):
    return None


def mssql_code(apps, schema_editor):
    return None


def test_run_python_mssql_override_wins_on_microsoft():
    op = dbawaremigrations.RunPython(pg_code, sqlite_code=sqlite_code, mssql_code=mssql_code)
    assert run_python_forwards(op, 'microsoft') is mssql_code


def test_run_python_mssql_falls_back_to_sqlite_without_override():
    op = dbawaremigrations.RunPython(pg_code, sqlite_code=sqlite_code)
    assert run_python_forwards(op, 'microsoft') is sqlite_code


def test_run_python_postgres_ignores_override():
    op = dbawaremigrations.RunPython(pg_code, sqlite_code=sqlite_code, mssql_code=mssql_code)
    assert run_python_forwards(op, 'postgresql') is pg_code
