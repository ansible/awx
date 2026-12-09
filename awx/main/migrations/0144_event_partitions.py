from django.db import migrations, models, connection

from ._vendor_aware import dbawaremigrations


def migrate_event_data(apps, schema_editor):
    # see: https://github.com/ansible/awx/issues/9039
    #
    # the goal of this function is -- for each job event table -- to:
    # - create a parent partition table
    # - .. with a single partition
    # - .. that includes all existing job events
    #
    # the new main_jobevent_parent table should have a new
    # denormalized column, job_created, this is used as a
    # basis for partitioning job event rows
    #
    # The initial partion will be a unique case. After
    # the migration is completed, awx should create
    # new partitions on an hourly basis, as needed.
    # All events for a given job should be placed in
    # a partition based on the job's _created time_.

    for tblname in ('main_jobevent', 'main_inventoryupdateevent', 'main_projectupdateevent', 'main_adhoccommandevent', 'main_systemjobevent'):
        with connection.cursor() as cursor:
            # mark existing table as _unpartitioned_*
            # we will drop this table after its data
            # has been moved over
            cursor.execute(f'ALTER TABLE {tblname} RENAME TO _unpartitioned_{tblname}')

            # create a copy of the table that we will use as a reference for schema
            # otherwise, the schema changes we would make on the old jobevents table
            # (namely, dropping the primary key constraint) would cause the migration
            # to suffer a serious performance degradation
            cursor.execute(f'CREATE TABLE tmp_{tblname} (LIKE _unpartitioned_{tblname} INCLUDING ALL)')

            # drop primary key constraint; in a partioned table
            # constraints must include the partition key itself
            # TODO: do more generic search for pkey constraints
            # instead of hardcoding this one that applies to main_jobevent
            cursor.execute(f'ALTER TABLE tmp_{tblname} DROP CONSTRAINT tmp_{tblname}_pkey')

            # create parent table
            cursor.execute(
                f'CREATE TABLE {tblname} (LIKE tmp_{tblname} INCLUDING ALL, job_created TIMESTAMP WITH TIME ZONE NOT NULL) PARTITION BY RANGE(job_created);'
            )

            cursor.execute(f'DROP TABLE tmp_{tblname}')

            # recreate primary key constraint
            cursor.execute(f'ALTER TABLE ONLY {tblname} ADD CONSTRAINT {tblname}_pkey_new PRIMARY KEY (id, job_created);')

    with connection.cursor() as cursor:
        """
        Big int migration introduced the brin index main_jobevent_job_id_brin_idx index. For upgardes, we drop the index, new installs do nothing.
        I have seen the second index in my dev environment. I can not find where in the code it was created. Drop it just in case
        """
        cursor.execute('DROP INDEX IF EXISTS main_jobevent_job_id_brin_idx')
        cursor.execute('DROP INDEX IF EXISTS main_jobevent_job_id_idx')


def migrate_event_data_sqlite(apps, schema_editor):
    return None


class FakeAddField(migrations.AddField):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        # PostgreSQL creates this column in the raw partitioning SQL above, so
        # there is nothing to do. SQL Server does not run that SQL: add the
        # column physically NOT NULL to match PostgreSQL's partition key while
        # keeping the nullable migration state used by the legacy proxy models.
        # Every other vendor (sqlite) runs neither that SQL nor the sqlite
        # branch, so the column must be added the normal way or nothing after
        # this migration can reference it.
        vendor = schema_editor.connection.vendor
        if vendor.startswith('postgres'):
            return
        if vendor == 'microsoft':
            to_state = to_state.clone()
            field = to_state.models[app_label, self.model_name_lower].fields[self.name].clone()
            field.null = False
            to_state.alter_field(app_label, self.model_name_lower, self.name, field, preserve_default=True)
        super().database_forwards(app_label, schema_editor, from_state, to_state)


class EventParentAlterField(migrations.AlterField):
    # The migration state describes the model field, not each database's
    # physical constraints. The event-to-parent relationship remains in the
    # model, so keep db_constraint=True in that shared state. This helper
    # changes a copy for SQL Server's schema operation: database_forwards()
    # uses it as the target state, while database_backwards() uses it as the
    # starting state when restoring the constraint.
    def _without_constraint(self, state, app_label):
        state = state.clone()
        field = state.models[app_label, self.model_name_lower].fields[self.name].clone()
        field.db_constraint = False
        state.alter_field(app_label, self.model_name_lower, self.name, field, preserve_default=True)
        return state

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == 'microsoft':
            # PostgreSQL creates new partitioned parent tables with LIKE.
            # LIKE copies columns and indexes, but not foreign-key constraints.
            # Because db_constraint is unchanged in Django's before-and-after
            # field states, AlterField does not add the missing FK afterward.
            # Job-event rows can therefore remain after a job is deleted, and
            # cleanup_jobs later reclaims those orphaned rows.
            #
            # SQL Server keeps the existing event tables and their FKs. Those
            # constraints would block deleting a parent while its event rows
            # remain. Remove the FK so deletion and orphan cleanup can work the
            # same way on SQL Server.
            to_state = self._without_constraint(to_state, app_label)
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == 'microsoft':
            # The physical SQL Server table has no FK after the forward step,
            # although the shared migration state still records db_constraint=True.
            # Django passes that post-operation state as from_state on reversal.
            # Make a copy describe the actual starting table; leave to_state
            # unchanged because it is the earlier schema with the FK to restore.
            from_state = self._without_constraint(from_state, app_label)

        # Calling super().database_backwards() would use AlterField's reverse
        # implementation, which calls self.database_forwards(). Here, that
        # would re-enter this class's SQL Server override and remove the FK
        # from to_state too. The schema editor would then see no FK to restore.
        # Django has already reversed the states, so call the base forward
        # implementation directly to change the SQL Server table from no FK
        # back to the earlier FK schema.
        super().database_forwards(app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    dependencies = [
        ('main', '0143_hostmetric'),
    ]

    operations = [
        dbawaremigrations.RunPython(migrate_event_data, sqlite_code=migrate_event_data_sqlite),
        FakeAddField(
            model_name='jobevent',
            name='job_created',
            field=models.DateTimeField(null=True, editable=False),
        ),
        FakeAddField(
            model_name='inventoryupdateevent',
            name='job_created',
            field=models.DateTimeField(null=True, editable=False),
        ),
        FakeAddField(
            model_name='projectupdateevent',
            name='job_created',
            field=models.DateTimeField(null=True, editable=False),
        ),
        FakeAddField(
            model_name='adhoccommandevent',
            name='job_created',
            field=models.DateTimeField(null=True, editable=False),
        ),
        FakeAddField(
            model_name='systemjobevent',
            name='job_created',
            field=models.DateTimeField(null=True, editable=False),
        ),
        migrations.CreateModel(
            name='UnpartitionedAdHocCommandEvent',
            fields=[],
            options={
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('main.adhoccommandevent',),
        ),
        migrations.CreateModel(
            name='UnpartitionedInventoryUpdateEvent',
            fields=[],
            options={
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('main.inventoryupdateevent',),
        ),
        migrations.CreateModel(
            name='UnpartitionedJobEvent',
            fields=[],
            options={
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('main.jobevent',),
        ),
        migrations.CreateModel(
            name='UnpartitionedProjectUpdateEvent',
            fields=[],
            options={
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('main.projectupdateevent',),
        ),
        migrations.CreateModel(
            name='UnpartitionedSystemJobEvent',
            fields=[],
            options={
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('main.systemjobevent',),
        ),
        EventParentAlterField(
            model_name='adhoccommandevent',
            name='ad_hoc_command',
            field=models.ForeignKey(
                db_index=False, editable=False, on_delete=models.deletion.DO_NOTHING, related_name='ad_hoc_command_events', to='main.AdHocCommand'
            ),
        ),
        migrations.AlterField(
            model_name='adhoccommandevent',
            name='created',
            field=models.DateTimeField(default=None, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name='adhoccommandevent',
            name='modified',
            field=models.DateTimeField(db_index=True, default=None, editable=False),
        ),
        migrations.AlterField(
            model_name='inventoryupdateevent',
            name='created',
            field=models.DateTimeField(default=None, editable=False, null=True),
        ),
        EventParentAlterField(
            model_name='inventoryupdateevent',
            name='inventory_update',
            field=models.ForeignKey(
                db_index=False, editable=False, on_delete=models.deletion.DO_NOTHING, related_name='inventory_update_events', to='main.InventoryUpdate'
            ),
        ),
        migrations.AlterField(
            model_name='inventoryupdateevent',
            name='modified',
            field=models.DateTimeField(db_index=True, default=None, editable=False),
        ),
        migrations.AlterField(
            model_name='jobevent',
            name='created',
            field=models.DateTimeField(default=None, editable=False, null=True),
        ),
        EventParentAlterField(
            model_name='jobevent',
            name='job',
            field=models.ForeignKey(db_index=False, editable=False, null=True, on_delete=models.deletion.DO_NOTHING, related_name='job_events', to='main.Job'),
        ),
        migrations.AlterField(
            model_name='jobevent',
            name='modified',
            field=models.DateTimeField(db_index=True, default=None, editable=False),
        ),
        migrations.AlterField(
            model_name='projectupdateevent',
            name='created',
            field=models.DateTimeField(default=None, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name='projectupdateevent',
            name='modified',
            field=models.DateTimeField(db_index=True, default=None, editable=False),
        ),
        EventParentAlterField(
            model_name='projectupdateevent',
            name='project_update',
            field=models.ForeignKey(
                db_index=False, editable=False, on_delete=models.deletion.DO_NOTHING, related_name='project_update_events', to='main.ProjectUpdate'
            ),
        ),
        migrations.AlterField(
            model_name='systemjobevent',
            name='created',
            field=models.DateTimeField(default=None, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name='systemjobevent',
            name='modified',
            field=models.DateTimeField(db_index=True, default=None, editable=False),
        ),
        EventParentAlterField(
            model_name='systemjobevent',
            name='system_job',
            field=models.ForeignKey(
                db_index=False, editable=False, on_delete=models.deletion.DO_NOTHING, related_name='system_job_events', to='main.SystemJob'
            ),
        ),
        dbawaremigrations.AlterIndexTogether(
            name='adhoccommandevent',
            index_together={
                ('ad_hoc_command', 'job_created', 'event'),
                ('ad_hoc_command', 'job_created', 'counter'),
                ('ad_hoc_command', 'job_created', 'uuid'),
            },
        ),
        dbawaremigrations.AlterIndexTogether(
            name='inventoryupdateevent',
            index_together={('inventory_update', 'job_created', 'counter'), ('inventory_update', 'job_created', 'uuid')},
        ),
        dbawaremigrations.AlterIndexTogether(
            name='jobevent',
            index_together={
                ('job', 'job_created', 'counter'),
                ('job', 'job_created', 'uuid'),
                ('job', 'job_created', 'event'),
                ('job', 'job_created', 'parent_uuid'),
            },
        ),
        dbawaremigrations.AlterIndexTogether(
            name='projectupdateevent',
            index_together={
                ('project_update', 'job_created', 'uuid'),
                ('project_update', 'job_created', 'event'),
                ('project_update', 'job_created', 'counter'),
            },
        ),
        dbawaremigrations.AlterIndexTogether(
            name='systemjobevent',
            index_together={('system_job', 'job_created', 'uuid'), ('system_job', 'job_created', 'counter')},
        ),
    ]
