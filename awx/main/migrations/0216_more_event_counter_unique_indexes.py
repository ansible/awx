"""Unique (<parent>, job_created, counter) indexes on the remaining partitioned event tables.

Migration 0215 standardized the uniqueness guarantee on the JobEvent table. This applies the
exact same conversion to the other partitioned event models -- ProjectUpdateEvent,
AdHocCommandEvent, InventoryUpdateEvent, and SystemJobEvent -- so adoption replays can never
store a duplicate event on any unified job type.

See 0215_event_counter_unique_index for the full rationale. In short: the unique index is created
ON ONLY the partitioned parent table (instant, no existing partition is rebuilt, new partitions
inherit it), the model state carries a UniqueConstraint with positional F() expressions so Django
manages a standalone CREATE/DROP INDEX rather than ALTER TABLE ADD/DROP CONSTRAINT, and the old
non-unique per-model counter index is removed. SQLite executes no SQL. SQL Server is a deliberate
no-op too; enforcing uniqueness there is deferred to AAP-105956.
"""

from django.db import migrations, models

from ._vendor_aware import dbawaremigrations


class Migration(migrations.Migration):
    dependencies = [
        ('main', '0215_event_counter_unique_index'),
    ]

    operations = [
        # ProjectUpdateEvent
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql='CREATE UNIQUE INDEX "main_projectupdateevent_counter_uniq" ON ONLY "main_projectupdateevent" ("project_update_id", "job_created", "counter")',
                    reverse_sql='DROP INDEX IF EXISTS "main_projectupdateevent_counter_uniq"',
                    sqlite_sql=dbawaremigrations.RunSQL.noop,
                    sqlite_reverse_sql=dbawaremigrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name='projectupdateevent',
                    constraint=models.UniqueConstraint(
                        models.F('project_update'), models.F('job_created'), models.F('counter'), name='main_projectupdateevent_counter_uniq'
                    ),
                ),
            ],
        ),
        dbawaremigrations.RemoveIndex(
            model_name='projectupdateevent',
            name='main_projec_project_69559a_idx',
        ),
        # AdHocCommandEvent
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql='CREATE UNIQUE INDEX "main_adhoccommandevent_counter_uniq" ON ONLY "main_adhoccommandevent" ("ad_hoc_command_id", "job_created", "counter")',
                    reverse_sql='DROP INDEX IF EXISTS "main_adhoccommandevent_counter_uniq"',
                    sqlite_sql=dbawaremigrations.RunSQL.noop,
                    sqlite_reverse_sql=dbawaremigrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name='adhoccommandevent',
                    constraint=models.UniqueConstraint(
                        models.F('ad_hoc_command'), models.F('job_created'), models.F('counter'), name='main_adhoccommandevent_counter_uniq'
                    ),
                ),
            ],
        ),
        dbawaremigrations.RemoveIndex(
            model_name='adhoccommandevent',
            name='main_adhocc_ad_hoc__a57777_idx',
        ),
        # InventoryUpdateEvent
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql='CREATE UNIQUE INDEX "main_inventoryupdateevent_counter_uniq" ON ONLY "main_inventoryupdateevent" ("inventory_update_id", "job_created", "counter")',
                    reverse_sql='DROP INDEX IF EXISTS "main_inventoryupdateevent_counter_uniq"',
                    sqlite_sql=dbawaremigrations.RunSQL.noop,
                    sqlite_reverse_sql=dbawaremigrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name='inventoryupdateevent',
                    constraint=models.UniqueConstraint(
                        models.F('inventory_update'), models.F('job_created'), models.F('counter'), name='main_inventoryupdateevent_counter_uniq'
                    ),
                ),
            ],
        ),
        dbawaremigrations.RemoveIndex(
            model_name='inventoryupdateevent',
            name='main_invent_invento_364dcb_idx',
        ),
        # SystemJobEvent
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql='CREATE UNIQUE INDEX "main_systemjobevent_counter_uniq" ON ONLY "main_systemjobevent" ("system_job_id", "job_created", "counter")',
                    reverse_sql='DROP INDEX IF EXISTS "main_systemjobevent_counter_uniq"',
                    sqlite_sql=dbawaremigrations.RunSQL.noop,
                    sqlite_reverse_sql=dbawaremigrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name='systemjobevent',
                    constraint=models.UniqueConstraint(
                        models.F('system_job'), models.F('job_created'), models.F('counter'), name='main_systemjobevent_counter_uniq'
                    ),
                ),
            ],
        ),
        dbawaremigrations.RemoveIndex(
            model_name='systemjobevent',
            name='main_system_system__73537a_idx',
        ),
    ]
