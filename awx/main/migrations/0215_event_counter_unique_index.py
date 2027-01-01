"""Unique (<parent fk>, job_created, counter) indexes on the partitioned event tables.

Adoption can stream one receptor work unit twice, so the callback receiver relies on these
indexes to refuse an event that is already stored. This covers all five partitioned event
models -- JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, and
SystemJobEvent -- so an adoption replay can never store a duplicate event on any unified job
type. The same conversion is applied to each, so it is generated in a loop over EVENT_TABLES.

Per table, the operations are:

  * CREATE UNIQUE INDEX ... ON ONLY the partitioned parent. ON ONLY is required so the unique
    index is NOT built on existing partitions, which may already contain duplicate
    (<fk>, job_created, counter) rows -- a normal AddConstraint / CREATE UNIQUE INDEX would
    scan that historical data and fail on it. The create is instant (no existing partition is
    rebuilt); every partition attached afterwards inherits the index. Existing partitions are
    left without it until cleanup drops them, and Postgres reports the parent index as invalid
    for that reason. job_created is the partition key, so a duplicate can never span partitions.

  * A model-state UniqueConstraint carrying positional F() expressions (not fields=), so Django
    manages a standalone CREATE UNIQUE INDEX / DROP INDEX matching the ON ONLY DDL, rather than
    ALTER TABLE ADD/DROP CONSTRAINT. This is kept in SeparateDatabaseAndState because the real
    DDL above diverges from what Django would emit (only by the ONLY keyword).

  * RemoveIndex of the old non-unique counter index. On PostgreSQL this DROP cascades to the
    existing partitions' copies, but each table keeps its other (<fk>, job_created, *) indexes,
    so event lookups stay indexed; the db-aware variant is a no-op on SQLite, where earlier
    table rewrites already dropped it.

SQLite shares the same CREATE UNIQUE INDEX template, minus the ONLY keyword: it has no
partitions, so a plain unique index on the table is correct (and ON ONLY would be a syntax
error there). SQL Server is a deliberate no-op; enforcing uniqueness there is deferred to
AAP-105956.

Django autodetects each change as RemoveIndex then AddConstraint; its PostgreSQL CREATE differs
from ours only by ONLY, and its reverse drops the unique index and recreates the non-unique one.
We create the unique index first, then drop the old one, within this atomic migration.
"""

from django.db import migrations, models

from ._vendor_aware import dbawaremigrations

# (table, foreign-key column, existing non-unique counter index to remove).
# The model name, FK field name, and new index name are all derived from these below.
EVENT_TABLES = (
    ('main_jobevent', 'job_id', 'main_jobeve_job_id_51c382_idx'),
    ('main_projectupdateevent', 'project_update_id', 'main_projec_project_69559a_idx'),
    ('main_inventoryupdateevent', 'inventory_update_id', 'main_invent_invento_364dcb_idx'),
    ('main_adhoccommandevent', 'ad_hoc_command_id', 'main_adhocc_ad_hoc__a57777_idx'),
    ('main_systemjobevent', 'system_job_id', 'main_system_system__73537a_idx'),
)

# One shared DDL template for both engines. Only the ``only`` slot differs: PostgreSQL passes
# ``'ONLY '`` so the unique index is created on just the partitioned parent (ON ONLY), while
# SQLite -- which has no partitions and does not understand ON ONLY -- passes ``''`` to create a
# plain unique index on the table.
CREATE_INDEX = 'CREATE UNIQUE INDEX "{uniq}" ON {only}"{table}" ("{fk}", "job_created", "counter")'
DROP_INDEX = 'DROP INDEX IF EXISTS "{uniq}"'


def _table_operations(table, fk_column, old_index):
    model_name = table.removeprefix('main_')
    fk_field = fk_column.removesuffix('_id')
    uniq_name = f'{table}_counter_uniq'
    return [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql=CREATE_INDEX.format(uniq=uniq_name, only='ONLY ', table=table, fk=fk_column),
                    reverse_sql=DROP_INDEX.format(uniq=uniq_name),
                    sqlite_sql=CREATE_INDEX.format(uniq=uniq_name, only='', table=table, fk=fk_column),
                    sqlite_reverse_sql=DROP_INDEX.format(uniq=uniq_name),
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name=model_name,
                    constraint=models.UniqueConstraint(models.F(fk_field), models.F('job_created'), models.F('counter'), name=uniq_name),
                ),
            ],
        ),
        dbawaremigrations.RemoveIndex(model_name=model_name, name=old_index),
    ]


class Migration(migrations.Migration):
    dependencies = [
        ('main', '0214_instance_departed_at'),
    ]

    operations = [op for row in EVENT_TABLES for op in _table_operations(*row)]
