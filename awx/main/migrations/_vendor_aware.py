"""Vendor-aware migration operations: per-database SQL/code overrides.

Historically the sqlite helper (hence the dbawaremigrations alias); now the
general dispatch point — non-postgres vendors follow the sqlite branch unless
an mssql_* override is given.
"""

from django.db import migrations, OperationalError


class RemoveIndex(migrations.RemoveIndex):
    """
    Database-aware RemoveIndex that tolerates SQLite's already-missing indexes.

    In Django 5.2+, SQLite table rewrites (triggered by AlterField operations)
    drop multi-column indexes, so an index added by an earlier migration can
    already be gone by the time a later migration removes it (this is why
    AlterIndexTogether and RenameIndex below skip it on SQLite too). On SQLite
    this ignores the resulting "no such index" error; on PostgreSQL, where the
    index really exists, it uses Django's standard DROP INDEX unchanged.
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if not schema_editor.connection.vendor.startswith('postgres'):
            # SQLite-specific handling: the index was never created here
            try:
                super().database_forwards(app_label, schema_editor, from_state, to_state)
            except OperationalError as exc:
                if 'no such index' in str(exc):
                    return
                raise
        else:
            # PostgreSQL: standard behavior
            super().database_forwards(app_label, schema_editor, from_state, to_state)


class AlterIndexTogether(migrations.AlterIndexTogether):
    """
    Database-aware AlterIndexTogether that handles SQLite's missing indexes gracefully.

    In Django 5.2+, SQLite table rewrites (triggered by AlterField operations)
    can drop multi-column indexes. For SQLite, this catches the ValueError and
    ignores it when the index doesn't exist. For PostgreSQL, uses standard behavior.
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if not schema_editor.connection.vendor.startswith('postgres'):
            # SQLite-specific handling: ignore missing indexes from table rewrites
            try:
                super().database_forwards(app_label, schema_editor, from_state, to_state)
            except ValueError as exc:
                if "Found wrong number (0) of constraints" in str(exc) or "Found wrong number (0) of indexes" in str(exc):
                    return
                raise
        else:
            # PostgreSQL: standard behavior
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if not schema_editor.connection.vendor.startswith('postgres'):
            # SQLite-specific handling: ignore missing indexes from table rewrites
            try:
                super().database_backwards(app_label, schema_editor, from_state, to_state)
            except ValueError as exc:
                if "Found wrong number (0) of constraints" in str(exc) or "Found wrong number (0) of indexes" in str(exc):
                    return
                raise
        else:
            # PostgreSQL: standard behavior
            super().database_backwards(app_label, schema_editor, from_state, to_state)


class RenameIndex(migrations.RenameIndex):
    """
    Database-aware RenameIndex that handles SQLite's missing indexes gracefully.

    In Django 5.2+, SQLite table rewrites (triggered by AlterField operations)
    can drop multi-column indexes. For SQLite, this catches the ValueError and
    ignores it when the index doesn't exist. For PostgreSQL, uses standard behavior.
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if not schema_editor.connection.vendor.startswith('postgres'):
            # SQLite-specific handling: ignore missing indexes from table rewrites
            try:
                super().database_forwards(app_label, schema_editor, from_state, to_state)
            except ValueError as exc:
                if "Found wrong number (0) of constraints" in str(exc) or "wrong number (0) of indexes" in str(exc):
                    return
                raise
        else:
            # PostgreSQL: standard behavior
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if not schema_editor.connection.vendor.startswith('postgres'):
            # SQLite-specific handling: ignore missing indexes from table rewrites
            try:
                super().database_backwards(app_label, schema_editor, from_state, to_state)
            except ValueError as exc:
                if "Found wrong number (0) of constraints" in str(exc) or "wrong number (0) of indexes" in str(exc):
                    return
                raise
        else:
            # PostgreSQL: standard behavior
            super().database_backwards(app_label, schema_editor, from_state, to_state)


class RunSQL(migrations.operations.special.RunSQL):
    """
    Bit of a hack here. Django actually wants this decision made in the router
    and we can pass **hints.
    """

    def __init__(self, *args, **kwargs):
        if 'sqlite_sql' not in kwargs:
            raise ValueError("sqlite_sql parameter required")
        sqlite_sql = kwargs.pop('sqlite_sql')

        self.sqlite_sql = sqlite_sql
        self.sqlite_reverse_sql = kwargs.pop('sqlite_reverse_sql', None)
        self.mssql_sql = kwargs.pop('mssql_sql', None)
        self.mssql_reverse_sql = kwargs.pop('mssql_reverse_sql', None)
        super().__init__(*args, **kwargs)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == 'microsoft' and self.mssql_sql is not None:
            self.sql = self.mssql_sql or migrations.RunSQL.noop
        elif not schema_editor.connection.vendor.startswith('postgres'):
            self.sql = self.sqlite_sql or migrations.RunSQL.noop
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == 'microsoft' and self.mssql_reverse_sql is not None:
            self.reverse_sql = self.mssql_reverse_sql or migrations.RunSQL.noop
        elif not schema_editor.connection.vendor.startswith('postgres'):
            self.reverse_sql = self.sqlite_reverse_sql or migrations.RunSQL.noop
        super().database_backwards(app_label, schema_editor, from_state, to_state)


class RunPython(migrations.operations.special.RunPython):
    """
    Bit of a hack here. Django actually wants this decision made in the router
    and we can pass **hints.
    """

    def __init__(self, *args, **kwargs):
        if 'sqlite_code' not in kwargs:
            raise ValueError("sqlite_code parameter required")
        sqlite_code = kwargs.pop('sqlite_code')

        self.sqlite_code = sqlite_code
        self.sqlite_reverse_code = kwargs.pop('sqlite_reverse_code', None)
        self.mssql_code = kwargs.pop('mssql_code', None)
        self.mssql_reverse_code = kwargs.pop('mssql_reverse_code', None)
        super().__init__(*args, **kwargs)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == 'microsoft' and self.mssql_code is not None:
            self.code = self.mssql_code or migrations.RunPython.noop
        elif not schema_editor.connection.vendor.startswith('postgres'):
            self.code = self.sqlite_code or migrations.RunPython.noop
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == 'microsoft' and self.mssql_reverse_code is not None:
            self.reverse_code = self.mssql_reverse_code or migrations.RunPython.noop
        elif not schema_editor.connection.vendor.startswith('postgres'):
            self.reverse_code = self.sqlite_reverse_code or migrations.RunPython.noop
        super().database_backwards(app_label, schema_editor, from_state, to_state)


class _sqlitemigrations:
    RunPython = RunPython
    RunSQL = RunSQL
    AlterIndexTogether = AlterIndexTogether
    RenameIndex = RenameIndex
    RemoveIndex = RemoveIndex


dbawaremigrations = _sqlitemigrations()
