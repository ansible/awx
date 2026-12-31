"""Database-specific behavior for Controller event schema migrations."""

import importlib
from unittest.mock import MagicMock

import django
import pytest
from django.apps import apps
from django.db import migrations, models
from django.db.migrations.state import ModelState, ProjectState


if not apps.ready:
    django.setup()


EVENT_MODELS = ('jobevent', 'inventoryupdateevent', 'projectupdateevent', 'adhoccommandevent', 'systemjobevent')
EVENT_PARENTS = (
    ('jobevent', 'job', 'job'),
    ('inventoryupdateevent', 'inventory_update', 'inventoryupdate'),
    ('projectupdateevent', 'project_update', 'projectupdate'),
    ('adhoccommandevent', 'ad_hoc_command', 'adhoccommand'),
    ('systemjobevent', 'system_job', 'systemjob'),
)


@pytest.mark.parametrize('model_name', EVENT_MODELS)
@pytest.mark.parametrize(('vendor', 'creates_column', 'not_null'), [('microsoft', True, False), ('postgresql', False, None), ('sqlite', True, True)])
def test_event_job_created_field_is_added_not_null_only_for_sql_server(model_name, vendor, creates_column, not_null):
    module = importlib.import_module('awx.main.migrations.0144_event_partitions')
    operation = next(
        operation
        for operation in module.Migration.operations
        if isinstance(operation, migrations.AddField) and operation.model_name == model_name and operation.name == 'job_created'
    )
    from_state = ProjectState()
    from_state.add_model(ModelState('main', model_name, [('id', models.BigAutoField(primary_key=True))]))
    to_state = from_state.clone()
    operation.state_forwards('main', to_state)
    editor = MagicMock()
    editor.connection.vendor = vendor
    editor.connection.alias = 'default'

    operation.database_forwards('main', editor, from_state, to_state)

    if creates_column:
        model, field = editor.add_field.call_args.args
        assert model._meta.db_table == f'main_{model_name}'
        assert field.name == 'job_created'
        # PostgreSQL's physical partition key is NOT NULL even though its
        # migration state and models are nullable for the legacy proxy
        # tables, and SQL Server matches that physically. sqlite runs
        # neither the raw partitioning SQL nor a vendor-dispatched branch
        # for this operation, so it adds the column the normal (nullable)
        # way or nothing after this migration can reference it.
        assert field.null is not_null
        assert to_state.apps.get_model('main', model_name)._meta.get_field('job_created').null is True
    else:
        editor.add_field.assert_not_called()


@pytest.mark.parametrize(('model_name', 'field_name', 'parent_name'), EVENT_PARENTS)
@pytest.mark.parametrize(('vendor', 'constraint'), [('microsoft', False), ('postgresql', True), ('sqlite', True)])
def test_event_parent_alter_uses_backend_specific_constraint(model_name, field_name, parent_name, vendor, constraint):
    module = importlib.import_module('awx.main.migrations.0144_event_partitions')
    operation = next(
        operation
        for operation in module.Migration.operations
        if isinstance(operation, migrations.AlterField) and operation.model_name == model_name and operation.name == field_name
    )
    from_state = ProjectState()
    from_state.add_model(ModelState('main', parent_name, [('id', models.AutoField(primary_key=True))]))
    from_state.add_model(
        ModelState(
            'main',
            model_name,
            [
                ('id', models.BigAutoField(primary_key=True)),
                (field_name, models.ForeignKey(f'main.{parent_name}', on_delete=models.CASCADE)),
            ],
        )
    )
    to_state = from_state.clone()
    operation.state_forwards('main', to_state)
    editor = MagicMock()
    editor.connection.vendor = vendor
    editor.connection.alias = 'default'

    operation.database_forwards('main', editor, from_state, to_state)

    _, old_field, new_field = editor.alter_field.call_args.args
    assert old_field.db_constraint is True
    assert new_field.db_constraint is constraint
    # The shared migration state describes the model, not backend-specific
    # database constraints.
    assert to_state.apps.get_model('main', model_name)._meta.get_field(field_name).db_constraint is True


@pytest.mark.parametrize(('model_name', 'field_name', 'parent_name'), EVENT_PARENTS)
@pytest.mark.parametrize(
    ('vendor', 'source_constraint'),
    [('microsoft', False), ('postgresql', True), ('sqlite', True)],
)
def test_reversing_event_parent_alter_restores_previous_fk(model_name, field_name, parent_name, vendor, source_constraint):
    module = importlib.import_module('awx.main.migrations.0144_event_partitions')
    operation = next(
        operation
        for operation in module.Migration.operations
        if isinstance(operation, migrations.AlterField) and operation.model_name == model_name and operation.name == field_name
    )
    before = ProjectState()
    before.add_model(ModelState('main', parent_name, [('id', models.AutoField(primary_key=True))]))
    before.add_model(
        ModelState(
            'main',
            model_name,
            [
                ('id', models.BigAutoField(primary_key=True)),
                (field_name, models.ForeignKey(f'main.{parent_name}', on_delete=models.CASCADE)),
            ],
        )
    )
    after = before.clone()
    operation.state_forwards('main', after)
    editor = MagicMock()
    editor.connection.vendor = vendor
    editor.connection.alias = 'default'

    operation.database_backwards('main', editor, after, before)

    _, old_field, new_field = editor.alter_field.call_args.args
    assert old_field.db_constraint is source_constraint
    assert old_field.remote_field.on_delete is models.DO_NOTHING
    assert new_field.db_constraint is True
    assert new_field.remote_field.on_delete is models.CASCADE
    assert after.apps.get_model('main', model_name)._meta.get_field(field_name).db_constraint is True
    assert before.apps.get_model('main', model_name)._meta.get_field(field_name).db_constraint is True


@pytest.mark.parametrize('model_name', EVENT_MODELS)
@pytest.mark.parametrize(('vendor', 'alters_column'), [('microsoft', True), ('postgresql', False), ('sqlite', False)])
def test_event_id_is_physically_widened_only_for_sql_server(model_name, vendor, alters_column):
    module = importlib.import_module('awx.main.migrations.0113_v370_event_bigint')
    operation = next(
        operation
        for operation in module.Migration.operations
        if isinstance(operation, migrations.AlterField) and operation.model_name == model_name and operation.name == 'id'
    )
    from_state = ProjectState()
    from_state.add_model(ModelState('main', model_name, [('id', models.AutoField(primary_key=True))]))
    to_state = from_state.clone()
    operation.state_forwards('main', to_state)
    editor = MagicMock()
    editor.connection.vendor = vendor
    editor.connection.alias = 'default'

    operation.database_forwards('main', editor, from_state, to_state)

    if alters_column:
        model, old_field, new_field = editor.alter_field.call_args.args
        assert model._meta.db_table == f'main_{model_name}'
        assert isinstance(old_field, models.AutoField)
        assert isinstance(new_field, models.BigAutoField)
    else:
        editor.alter_field.assert_not_called()


@pytest.mark.parametrize(
    ('model_name', 'parent', 'old_suffixes', 'new_suffixes'),
    [
        ('jobevent', 'job', ('event', 'uuid', 'parent_uuid', 'start_line', 'end_line'), ('event', 'uuid', 'parent_uuid', 'counter')),
        ('adhoccommandevent', 'ad_hoc_command', ('event', 'uuid', 'start_line', 'end_line'), ('event', 'uuid', 'counter')),
        ('inventoryupdateevent', 'inventory_update', ('uuid', 'start_line', 'end_line'), ('uuid', 'counter')),
        ('projectupdateevent', 'project_update', ('event', 'uuid', 'start_line', 'end_line'), ('event', 'uuid', 'counter')),
        ('systemjobevent', 'system_job', ('uuid', 'start_line', 'end_line'), ('uuid', 'counter')),
    ],
)
def test_mssql_backend_preserves_legacy_indexes_until_partition_indexes_are_created(model_name, parent, old_suffixes, new_suffixes):
    """Run the real backend's 0113 index-drop and 0144 index-replacement logic without a DB."""
    schema = pytest.importorskip('mssql.schema')
    bigint = importlib.import_module('awx.main.migrations.0113_v370_event_bigint')
    partitions = importlib.import_module('awx.main.migrations.0144_event_partitions')
    old_indexes = {(parent, suffix) for suffix in old_suffixes}
    state = ProjectState()
    state.add_model(
        ModelState(
            'main',
            model_name,
            [
                ('id', models.AutoField(primary_key=True)),
                (parent, models.IntegerField(db_column=f'{parent}_id')),
                ('event', models.CharField(max_length=100)),
                ('uuid', models.CharField(max_length=1024)),
                ('parent_uuid', models.CharField(max_length=1024)),
                ('start_line', models.IntegerField()),
                ('end_line', models.IntegerField()),
                ('counter', models.IntegerField()),
                ('job_created', models.DateTimeField()),
            ],
            options={'index_together': old_indexes},
        )
    )
    widen = next(op for op in bigint.Migration.operations if isinstance(op, migrations.AlterField) and op.model_name == model_name)
    widened = state.clone()
    widen.state_forwards('main', widened)

    connection = MagicMock()
    connection.vendor = 'microsoft'
    connection.alias = 'default'
    connection.features.supports_comments = False
    connection.features.supports_combined_alters = False
    connection.features.connection_persists_old_columns = False
    editor = schema.DatabaseSchemaEditor(connection)
    editor.deferred_sql = []
    catalog = {(f'{parent}_id', suffix) for suffix in old_suffixes}
    editor._constraint_names = lambda model, columns=None, **kwargs: (
        [index for index in catalog if columns is None or tuple(columns) == index] if kwargs.get('index') else []
    )
    editor._delete_constraint_sql = lambda sql, model, name: ('drop', name)
    editor._create_index_sql = lambda model, fields, **kwargs: ('create', tuple(field.column for field in fields))

    def execute(sql, params=()):
        if isinstance(sql, tuple):
            action, columns = sql
            if action == 'drop':
                catalog.remove(columns)
            elif action == 'create':
                catalog.add(columns)

    editor.execute = execute
    editor.quote_name = lambda name: f'[{name}]'
    editor._create_index_name = lambda *args, **kwargs: 'pk_name'
    editor._alter_column_type_sql = lambda *args, **kwargs: (('ALTER COLUMN [id] bigint', []), [])
    editor._delete_unique_constraints = lambda *args, **kwargs: None
    editor._delete_indexes = lambda *args, **kwargs: None
    editor.alter_field = lambda model, old, new: editor._alter_field(
        model, old, new, 'int', 'bigint', {'type': 'int', 'check': None}, {'type': 'bigint', 'check': None}
    )
    widen.database_forwards('main', editor, state, widened)

    index_operation = next(op for op in partitions.Migration.operations if isinstance(op, migrations.AlterIndexTogether) and op.name == model_name)
    partitioned = widened.clone()
    index_operation.state_forwards('main', partitioned)
    index_operation.database_forwards('main', editor, widened, partitioned)

    assert catalog == {(f'{parent}_id', 'job_created', suffix) for suffix in new_suffixes}


@pytest.mark.parametrize('vendor', ['microsoft', 'postgresql', 'sqlite'])
def test_event_counter_indexes_are_created_and_reversed_only_on_sql_server(vendor):
    module = importlib.import_module('awx.main.migrations.0215_event_counter_unique_index')
    operation = next(
        operation
        for operation in module.Migration.operations
        if isinstance(operation, migrations.RunPython) and operation.code.__name__ == 'create_mssql_counter_indexes'
    )
    editor = MagicMock()
    editor.connection.vendor = vendor
    editor.quote_name.side_effect = lambda name: f'[{name}]'

    operation.code(None, editor)
    created = [call.args[0] for call in editor.execute.call_args_list]
    editor.execute.reset_mock()
    operation.reverse_code(None, editor)
    dropped = [call.args[0] for call in editor.execute.call_args_list]

    if vendor != 'microsoft':
        assert created == []
        assert dropped == []
        return

    assert len(created) == len(module.EVENT_TABLES)
    assert len(dropped) == len(module.EVENT_TABLES)
    for (table, job_ref), create_sql, drop_sql in zip(module.EVENT_TABLES, created, dropped, strict=True):
        assert f'CREATE UNIQUE INDEX [{table}_counter_uniq] ON [{table}]' in create_sql
        assert f'([{job_ref}], [job_created], [counter])' in create_sql
        assert f'[{job_ref}] IS NOT NULL' in create_sql
        assert '[job_created] IS NOT NULL' in create_sql
        assert '[counter] IS NOT NULL' in create_sql
        assert drop_sql == f'DROP INDEX [{table}_counter_uniq] ON [{table}]'
