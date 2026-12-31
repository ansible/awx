"""Exercise the SQL Server event lifecycle without a configured AWX deployment."""

import ast
import datetime as datetime_module
import re
import threading
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import psycopg
import django
from django.apps import apps
from django.core.management.base import CommandError
from django.db import DatabaseError, IntegrityError, ProgrammingError, connections, models
from django.db.models import Max, Min
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.sql.subqueries import DeleteQuery


MAIN = Path(__file__).resolve().parents[3]


def load_definition(path, name, namespace):
    tree = ast.parse(path.read_text())
    node = next(item for item in tree.body if getattr(item, 'name', None) == name)
    nodes = [node]
    if name in ('Command', 'DeleteMeta'):
        nodes.insert(0, next(item for item in tree.body if getattr(item, 'name', None) == '_ensure_project_cleanup_supported'))
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec'), namespace)
    return namespace[name]


def test_sql_server_does_not_attempt_postgresql_partition_creation():
    transaction = MagicMock()
    transaction.atomic.side_effect = AssertionError('SQL Server should not create PostgreSQL partitions')
    function = load_definition(
        MAIN / 'utils' / 'common.py',
        'create_partition',
        {
            'connection': SimpleNamespace(vendor='microsoft'),
            'transaction': transaction,
            'timedelta': timedelta,
            'ProgrammingError': ProgrammingError,
            'IntegrityError': IntegrityError,
            'DatabaseError': DatabaseError,
        },
    )

    function('main_jobevent', start=datetime(2026, 1, 1, tzinfo=UTC))
    transaction.atomic.assert_not_called()


@pytest.mark.parametrize('dry_run', [False, True])
def test_sql_server_retention_deletes_only_events_for_selected_jobs_in_chunks(dry_run):
    event_rows = {1: 100, 2: 1001, 3: 2200, 4: 9999}
    job_rows = {100, 1001, 2200, 9999}
    batches = []

    class Events:
        @staticmethod
        def filter(**kwargs):
            ids = kwargs['job_id__in']
            batches.append(list(ids))

            class Query:
                def delete(self):
                    removed = [event_id for event_id, job_id in list(event_rows.items()) if job_id in ids]
                    for event_id in removed:
                        del event_rows[event_id]
                    return len(removed), {}

                def count(self):
                    return sum(1 for job_id in event_rows.values() if job_id in ids)

            return Query()

    class Jobs:
        @staticmethod
        def filter(**kwargs):
            ids = kwargs['pk__in']

            class Query:
                def delete(self):
                    assert all(job_id not in ids for job_id in event_rows.values())
                    job_rows.difference_update(ids)
                    return len(ids), {}

            return Query()

    class Event:
        objects = Events()

    class JobClass:
        objects = Jobs()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'job_id')

    namespace = {'connection': SimpleNamespace(vendor='microsoft'), 'Job': object, 'ProjectUpdate': type('ProjectUpdate', (), {}), 'JHS_CHUNK_SIZE': 1000}
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=JobClass, cutoff=None, dry_run=dry_run)
    metadata.jobs_pk_list = list(range(1, 2201))
    metadata.jobs_no_delete_count = 1
    metadata.jobs_to_delete_count = 2200
    metadata.find_jobs_to_delete = lambda: None
    metadata.identify_excluded_partitions = lambda: pytest.fail('PostgreSQL partition discovery must not run')

    assert metadata.delete() == (1, 2200)
    if dry_run:
        assert event_rows == {1: 100, 2: 1001, 3: 2200, 4: 9999}
        assert job_rows == {100, 1001, 2200, 9999}
        # Dry run estimates the event deletes with the same chunking
        # instead of skipping them silently.
        assert [len(batch) for batch in batches] == [1000, 1000, 200]
    else:
        assert event_rows == {4: 9999}
        assert job_rows == {9999}
        assert [len(batch) for batch in batches] == [1000, 1000, 200]
    assert metadata.events_deleted_count == 3


@pytest.mark.parametrize('dry_run', [False, True])
def test_sql_server_delete_jobs_pre_deletes_job_host_summaries_per_chunk(dry_run):
    events = []

    def pre_delete_job_host_summaries(job_pks, logger=None):
        events.append(('pre-delete', list(job_pks)))

    class Jobs:
        @staticmethod
        def filter(**kwargs):
            ids = kwargs['pk__in']

            class Query:
                def delete(self):
                    events.append(('delete jobs', list(ids)))

            return Query()

    class JobClass:
        objects = Jobs()

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': JobClass,
        'ProjectUpdate': type('ProjectUpdate', (), {}),
        'JHS_CHUNK_SIZE': 1000,
        '_pre_delete_job_host_summaries': pre_delete_job_host_summaries,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=JobClass, cutoff=None, dry_run=dry_run)
    metadata.jobs_pk_list = list(range(1, 2201))

    metadata.delete_jobs()

    if dry_run:
        assert events == []
        return
    assert [kind for kind, _chunk in events] == ['pre-delete', 'delete jobs'] * 3
    # JobHostSummary rows are pre-deleted chunk by chunk, each before its jobs.
    pre_delete_chunks = [chunk for kind, chunk in events if kind == 'pre-delete']
    assert pre_delete_chunks == [chunk for kind, chunk in events if kind == 'delete jobs']
    assert [len(chunk) for chunk in pre_delete_chunks] == [1000, 1000, 200]


def test_sql_server_retention_deletes_dependent_inventory_update_events_in_chunks():
    deleted_job_events = []
    deleted_inventory_events = []

    class JobEvents:
        @staticmethod
        def filter(**kwargs):
            ids = kwargs['job_id__in']

            class Query:
                def delete(self):
                    deleted_job_events.append(list(ids))
                    return len(ids), {}

            return Query()

    class InventoryEvents:
        @staticmethod
        def filter(**kwargs):
            ids = kwargs['inventory_update_id__in']

            class Query:
                def delete(self):
                    deleted_inventory_events.append(list(ids))
                    return len(ids), {}

            return Query()

    class JobEvent:
        objects = JobEvents()

    class InventoryUpdateEvent:
        objects = InventoryEvents()

    class JobClass:
        event_parent_key = classmethod(lambda cls: 'job_id')
        event_class = JobEvent

    class InventoryUpdate:
        event_parent_key = classmethod(lambda cls: 'inventory_update_id')
        event_class = InventoryUpdateEvent

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': type('ProjectUpdate', (), {}),
        'InventoryUpdate': InventoryUpdate,
        'JHS_CHUNK_SIZE': 1000,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=JobClass, cutoff=None, dry_run=False)
    metadata.jobs_pk_list = [7, 8]
    # Inventory updates whose project updates were skipped must still lose their events.
    metadata.dependent_inventory_pks = list(range(3001, 4999))

    metadata.delete_mssql_events()

    assert deleted_job_events == [[7, 8]]
    assert [len(chunk) for chunk in deleted_inventory_events] == [1000, 998]
    assert deleted_inventory_events[0] == list(range(3001, 4001))
    assert deleted_inventory_events[1] == list(range(4001, 4999))


@pytest.mark.parametrize('dry_run', [False, True])
@pytest.mark.parametrize('mode', ['jobs', 'ad_hoc_commands', 'inventory_updates', 'management_jobs', 'workflow_jobs', 'notifications'])
def test_sql_server_cleanup_command_uses_only_unpartitioned_retention(dry_run, mode):
    class Signal:
        def __init__(self):
            self.lock = threading.Lock()
            self.receivers = []
            self.sender_receivers_cache = {}

    signal_names = ('pre_save', 'post_save', 'pre_delete', 'post_delete', 'm2m_changed')
    namespace = {
        'BaseCommand': object,
        'CommandError': RuntimeError,
        'connection': SimpleNamespace(vendor='microsoft'),
        'transaction': SimpleNamespace(atomic=nullcontext),
        'now': lambda: datetime(2026, 1, 1, tzinfo=UTC),
        'datetime': datetime_module,
        'apps': SimpleNamespace(get_model=lambda *_args: pytest.fail('legacy table cleanup must not run')),
        **{name: Signal() for name in signal_names},
    }
    command_class = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'Command', namespace)
    command = command_class()
    command.logger = MagicMock()
    command.init_logging = lambda: None
    calls = []
    if mode == 'notifications':
        command.cleanup_notifications = lambda: calls.append('retention') or (2, 3)
    else:
        setattr(command, f'cleanup_{mode}', lambda: pytest.fail('PostgreSQL legacy cleanup must not run'))
        setattr(command, f'cleanup_{mode}_partition', lambda: calls.append('retention') or (2, 3))
    command._delete_unpartitioned_table = lambda *_args: pytest.fail('legacy table cleanup must not run')

    command.handle(dry_run=dry_run, days=30, **{f'only_{mode}': True})
    assert calls == ['retention']


def test_sql_server_cleanup_runs_orphan_reclamation_after_retention_commits():
    effects = []

    class Atomic:
        def __enter__(self):
            effects.append('transaction begin')

        def __exit__(self, *exc):
            effects.append('transaction commit')
            return False

    class Signal:
        def __init__(self):
            self.lock = threading.Lock()
            self.receivers = []
            self.sender_receivers_cache = {}

    class DeleteMetaStub:
        def __init__(self, logger, job_class, cutoff, dry_run):
            self.dry_run = dry_run
            self.jobs_no_delete_count = 0
            self.jobs_to_delete_count = 0

        def delete(self):
            effects.append('retention delete')
            return (0, 0)

        def delete_mssql_orphan_events(self):
            effects.append('orphan reclamation')

    namespace = {
        'BaseCommand': object,
        'CommandError': RuntimeError,
        'connection': SimpleNamespace(vendor='microsoft'),
        'transaction': SimpleNamespace(atomic=Atomic),
        'now': lambda: datetime(2026, 1, 1, tzinfo=UTC),
        'datetime': datetime_module,
        'DeleteMeta': DeleteMetaStub,
        'Job': object,
        **{name: Signal() for name in ('pre_save', 'post_save', 'pre_delete', 'post_delete', 'm2m_changed')},
    }
    command_class = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'Command', namespace)
    command = command_class()
    command.logger = MagicMock()
    command.init_logging = lambda: None

    command.handle(dry_run=False, days=30, only_jobs=True)

    # Orphan reclamation must run outside the retention transaction so each
    # of its pk windows can commit; running it inside would hold every lock
    # until the end of the whole cleanup run.
    assert effects == ['transaction begin', 'retention delete', 'transaction commit', 'orphan reclamation']


@pytest.mark.parametrize('mode', ['jobs', 'project_updates'])
def test_postgresql_cleanup_command_keeps_legacy_and_partition_paths(mode):
    class Signal:
        def __init__(self):
            self.lock = threading.Lock()
            self.receivers = []
            self.sender_receivers_cache = {}

    class JobModel:
        event_class = object

    signal_names = ('pre_save', 'post_save', 'pre_delete', 'post_delete', 'm2m_changed')
    namespace = {
        'BaseCommand': object,
        'CommandError': RuntimeError,
        'connection': SimpleNamespace(vendor='postgresql'),
        'transaction': SimpleNamespace(atomic=nullcontext),
        'now': lambda: datetime(2026, 1, 1, tzinfo=UTC),
        'datetime': datetime_module,
        'apps': SimpleNamespace(get_model=lambda *_args: JobModel),
        **{name: Signal() for name in signal_names},
    }
    command_class = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'Command', namespace)
    command = command_class()
    command.logger = MagicMock()
    command.init_logging = lambda: None
    calls = []
    setattr(command, f'cleanup_{mode}', lambda: calls.append('legacy') or (2, 3))
    setattr(command, f'cleanup_{mode}_partition', lambda: calls.append('partition') or (4, 5))
    command._delete_unpartitioned_table = lambda _model: calls.append('legacy-table')

    command.handle(dry_run=False, days=30, **{f'only_{mode}': True})
    assert calls == ['legacy', 'partition', 'legacy-table']
    command.logger.log.assert_called_once_with(99, '%s: %d deleted, %d skipped.', mode.replace('_', ' '), 8, 6)


def test_sql_server_project_cleanup_solo_selection_fails_before_side_effects():
    effects = []

    class Signal:
        def __init__(self):
            self.lock = threading.Lock()
            self.receivers = ['preserve']
            self.sender_receivers_cache = {'preserve': True}

    signals = {name: Signal() for name in ('pre_save', 'post_save', 'pre_delete', 'post_delete', 'm2m_changed')}
    namespace = {
        'BaseCommand': object,
        'CommandError': CommandError,
        'connection': SimpleNamespace(vendor='microsoft'),
        'transaction': SimpleNamespace(atomic=lambda: effects.append('transaction') or nullcontext()),
        'now': lambda: datetime(2026, 1, 1, tzinfo=UTC),
        'datetime': datetime_module,
        **signals,
    }
    command_class = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'Command', namespace)
    command = command_class()
    command.logger = MagicMock()
    command.init_logging = lambda: None
    for name in ('jobs', 'ad_hoc_commands', 'project_updates', 'inventory_updates', 'management_jobs', 'workflow_jobs', 'notifications'):
        setattr(command, f'cleanup_{name}', lambda: effects.append('delete') or (0, 0))
        if name != 'notifications':
            setattr(command, f'cleanup_{name}_partition', lambda: effects.append('delete') or (0, 0))

    with pytest.raises(CommandError, match='SQL Server.*project-update.*unsupported.*concurrency-safe'):
        command.handle(dry_run=False, days=30, only_project_updates=True)

    assert effects == []
    assert all(signal.receivers == ['preserve'] and signal.sender_receivers_cache == {'preserve': True} for signal in signals.values())


@pytest.mark.parametrize(
    ('options', 'expected_cleanup'),
    [
        ({}, 6),
        ({f'only_{mode}': True for mode in ('jobs', 'project_updates')}, 1),
    ],
)
def test_sql_server_cleanup_skips_project_updates_with_warning(options, expected_cleanup):
    effects = []

    class Signal:
        def __init__(self):
            self.lock = threading.Lock()
            self.receivers = []
            self.sender_receivers_cache = {}

    namespace = {
        'BaseCommand': object,
        'CommandError': CommandError,
        'connection': SimpleNamespace(vendor='microsoft'),
        'transaction': SimpleNamespace(atomic=nullcontext),
        'now': lambda: datetime(2026, 1, 1, tzinfo=UTC),
        'datetime': datetime_module,
        **{name: Signal() for name in ('pre_save', 'post_save', 'pre_delete', 'post_delete', 'm2m_changed')},
    }
    command_class = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'Command', namespace)
    command = command_class()
    command.logger = MagicMock()
    command.init_logging = lambda: None
    for name in ('jobs', 'ad_hoc_commands', 'project_updates', 'inventory_updates', 'management_jobs', 'workflow_jobs', 'notifications'):
        marker = 'project-delete' if name == 'project_updates' else 'delete'
        setattr(command, f'cleanup_{name}', lambda marker=marker: effects.append(marker) or (0, 0))
        if name != 'notifications':
            setattr(command, f'cleanup_{name}_partition', lambda marker=marker: effects.append(marker) or (0, 0))

    command.handle(dry_run=False, days=30, **options)

    assert effects.count('project-delete') == 0
    assert effects.count('delete') == expected_cleanup
    command.logger.warning.assert_called_once()
    assert 'skipping project updates' in str(command.logger.warning.call_args)


def test_sql_server_project_cleanup_dry_run_is_allowed():
    class Signal:
        def __init__(self):
            self.lock = threading.Lock()
            self.receivers = []
            self.sender_receivers_cache = {}

    namespace = {
        'BaseCommand': object,
        'CommandError': CommandError,
        'connection': SimpleNamespace(vendor='microsoft'),
        'transaction': SimpleNamespace(atomic=nullcontext),
        'now': lambda: datetime(2026, 1, 1, tzinfo=UTC),
        'datetime': datetime_module,
        **{name: Signal() for name in ('pre_save', 'post_save', 'pre_delete', 'post_delete', 'm2m_changed')},
    }
    command_class = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'Command', namespace)
    command = command_class()
    command.logger = MagicMock()
    command.init_logging = lambda: None
    command.cleanup_project_updates_partition = lambda: (2, 3)

    command.handle(only_project_updates=True, dry_run=True, days=30)
    command.logger.log.assert_called_once_with(99, '%s: %d would be deleted, %d would be skipped.', 'project updates', 3, 2)


def test_sql_server_legacy_project_cleanup_fails_before_queries_or_deletions():
    effects = []
    query = SimpleNamespace(iterator=lambda: iter(()), count=lambda: 0)
    project_update = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kwargs: effects.append('query') or query))
    namespace = {
        'BaseCommand': object,
        'CommandError': CommandError,
        'connection': SimpleNamespace(vendor='microsoft'),
        'ProjectUpdate': project_update,
    }
    command_class = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'Command', namespace)
    command = command_class()
    command.dry_run = False
    command.cutoff = None
    command.logger = MagicMock()
    command._delete_unpartitioned_events = lambda *args: effects.append('delete events')

    with pytest.raises(CommandError, match='SQL Server.*project-update.*unsupported.*concurrency-safe'):
        command.cleanup_project_updates()
    assert effects == []


@pytest.mark.parametrize(('native_code', 'is_duplicate'), [(2601, True), (2627, True), (547, False), (515, False)])
def test_sql_server_duplicate_detection_does_not_swallow_other_integrity_errors(native_code, is_duplicate):
    function = load_definition(
        MAIN / 'dispatch' / 'worker' / 'callback.py',
        '_is_unique_constraint_violation',
        {'django_connection': SimpleNamespace(vendor='microsoft'), 'psycopg': psycopg},
    )
    error = IntegrityError('database error')
    error.__cause__ = Exception('23000', f'[23000] synthetic error ({native_code}) (SQLExecDirectW)')
    assert function(error) is is_duplicate


def test_sql_server_duplicate_detection_falls_back_to_private_helper_on_older_dab():
    """Devel images published before the public alias must keep working."""
    import sys
    import types

    function = load_definition(
        MAIN / 'dispatch' / 'worker' / 'callback.py',
        '_is_unique_constraint_violation',
        {'django_connection': SimpleNamespace(vendor='microsoft'), 'psycopg': psycopg},
    )
    error = IntegrityError('database error')
    error.__cause__ = Exception('23000', '[23000] synthetic error (2601) (SQLExecDirectW)')

    # An older DAB publishes only the private helper.
    older_dab = types.ModuleType('ansible_base.lib.mssql.bulk')
    from_older_dab = object()
    older_dab._is_unique_key_violation = lambda exc: from_older_dab

    with patch.dict(sys.modules, {'ansible_base.lib.mssql.bulk': older_dab}):
        assert function(error) is from_older_dab


def test_postgresql_duplicate_detection_is_preserved():
    function = load_definition(
        MAIN / 'dispatch' / 'worker' / 'callback.py',
        '_is_unique_constraint_violation',
        {'django_connection': SimpleNamespace(vendor='postgresql'), 'psycopg': psycopg},
    )
    error = IntegrityError('database error')
    error.__cause__ = psycopg.errors.UniqueViolation('duplicate key')
    assert function(error) is True


@pytest.mark.parametrize('kind', ['project', 'inventory'])
def test_sql_server_retention_excludes_referenced_updates(kind):
    """Last/current updates and projects with dependent inventory updates must survive."""

    class Query:
        def __init__(self, rows):
            self.rows = rows

        def values_list(self, *fields, flat=False):
            return [row[fields[0]] if flat else tuple(row[field] for field in fields) for row in self.rows]

        def __or__(self, other):
            return Query(list({row['pk']: row for row in self.rows + other.rows}.values()))

        def count(self):
            return len(self.rows)

    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    old = cutoff - timedelta(days=1)
    new = cutoff + timedelta(days=1)
    parent = 'project' if kind == 'project' else 'inventory_source'
    source = 'scm_type' if kind == 'project' else 'source'
    rows = [
        {'pk': 1, 'status': 'successful', 'created': old},  # deletable
        {'pk': 2, 'status': 'successful', 'created': old},  # last update
        {'pk': 3, 'status': 'running', 'created': old},
        {'pk': 4, 'status': 'successful', 'created': new},
        {'pk': 5, 'status': 'successful', 'created': old},  # deletable; referenced by a running dependent for project updates
        {'pk': 6, 'status': 'successful', 'created': old},  # current update
        {'pk': 7, 'status': 'new', 'created': old},  # 'new' is cleanable; cleanup active states match upstream on every vendor
    ]
    for row in rows:
        row.update({f'{parent}__{source}': 'scm', f'{parent}__current_job_id': 6, f'{parent}__last_job_id': 2})

    class Manager:
        def filter(self, **kwargs):
            if 'source_project_update_id__in' in kwargs:
                return Query(
                    [
                        {
                            'pk': 50,
                            'source_project_update_id': 5,
                            'status': 'running',
                            'created': old,
                            'inventory_source__source': 'scm',
                            'inventory_source__current_job_id': None,
                            'inventory_source__last_job_id': None,
                        }
                    ]
                    if 5 in kwargs['source_project_update_id__in']
                    else []
                )
            return Query(
                [
                    row
                    for row in rows
                    if ('created__lt' in kwargs and row['created'] < kwargs['created__lt'])
                    or ('created__gte' in kwargs and row['created'] >= kwargs['created__gte'])
                    or ('status__in' in kwargs and row['status'] in kwargs['status__in'])
                ]
            )

    class ProjectUpdate:
        objects = Manager()

    class InventoryUpdate:
        objects = Manager()

    job_class = ProjectUpdate if kind == 'project' else InventoryUpdate
    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': ProjectUpdate,
        'InventoryUpdate': InventoryUpdate,
        'JHS_CHUNK_SIZE': 1000,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=job_class, cutoff=cutoff, dry_run=True)
    metadata.find_jobs_to_delete()

    assert metadata.jobs_pk_list == ([1, 7] if kind == 'project' else [1, 5, 7])
    assert metadata.jobs_to_delete_count == (2 if kind == 'project' else 3)
    assert metadata.jobs_no_delete_count == (5 if kind == 'project' else 4)


def test_project_dependency_lookup_stays_within_sql_server_parameter_limit():
    batches = []
    old_rows = [(pk, 'successful', None, '', None, None) for pk in range(1, 2202)]

    class Query:
        def __init__(self, rows):
            self.rows = rows

        def values_list(self, *fields, **kwargs):
            return self.rows

        def __or__(self, other):
            return self

        def count(self):
            return len(self.rows)

    class ProjectManager:
        def filter(self, **kwargs):
            return Query(old_rows if 'created__lt' in kwargs else [])

    class InventoryManager:
        def filter(self, **kwargs):
            batches.append(kwargs['source_project_update_id__in'])
            return Query([])

    class ProjectUpdate:
        objects = ProjectManager()

    class InventoryUpdate:
        objects = InventoryManager()

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': ProjectUpdate,
        'InventoryUpdate': InventoryUpdate,
        'JHS_CHUNK_SIZE': 1000,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=ProjectUpdate, cutoff=None, dry_run=True)
    metadata.find_jobs_to_delete()

    assert [len(batch) for batch in batches] == [1000, 1000, 201]
    assert metadata.jobs_to_delete_count == 2201
    assert metadata.jobs_no_delete_count == 0


def test_project_cleanup_dry_run_estimates_eligible_inventory_updates():
    dry_run = True
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    old, recent = cutoff - timedelta(days=1), cutoff + timedelta(days=1)
    projects = {
        pk: {'pk': pk, 'status': 'successful', 'created': old, 'project__scm_type': '', 'project__current_job_id': None, 'project__last_job_id': None}
        for pk in range(1, 7)
    }
    inventories = {
        101: {'pk': 101, 'source_project_update_id': 1, 'status': 'successful', 'created': old},
        102: {'pk': 102, 'source_project_update_id': 2, 'status': 'running', 'created': old},
        103: {'pk': 103, 'source_project_update_id': 3, 'status': 'successful', 'created': recent},
        104: {'pk': 104, 'source_project_update_id': 4, 'status': 'successful', 'created': old},
        105: {'pk': 105, 'source_project_update_id': 5, 'status': 'successful', 'created': old},
        106: {'pk': 106, 'source_project_update_id': 2, 'status': 'successful', 'created': old},
    }
    for pk, row in inventories.items():
        row.update({'inventory_source__source': 'scm', 'inventory_source__current_job_id': 104, 'inventory_source__last_job_id': 105})
    events = {pk: pk for pk in inventories}

    class Query:
        def __init__(self, rows, delete=None):
            self.rows = list(rows)
            self._delete = delete

        def values_list(self, *fields, flat=False):
            return [row[fields[0]] if flat else tuple(row[field] for field in fields) for row in self.rows]

        def __or__(self, other):
            return Query(self.rows + other.rows)

        def count(self):
            return len(self.rows)

        def delete(self):
            self._delete()

    class ProjectManager:
        def filter(self, **kwargs):
            if 'pk__in' in kwargs:
                ids = set(kwargs['pk__in'])

                def delete():
                    for pk in ids:
                        projects.pop(pk, None)
                    for pk, row in list(inventories.items()):
                        if row['source_project_update_id'] in ids:
                            assert pk not in events
                            del inventories[pk]

                return Query([], delete)
            return Query(
                [
                    row
                    for row in projects.values()
                    if ('created__lt' in kwargs and row['created'] < kwargs['created__lt'])
                    or ('created__gte' in kwargs and row['created'] >= kwargs['created__gte'])
                    or ('status__in' in kwargs and row['status'] in kwargs['status__in'])
                ]
            )

    class InventoryManager:
        def filter(self, **kwargs):
            return Query(row for row in inventories.values() if row['source_project_update_id'] in kwargs['source_project_update_id__in'])

    class EventManager:
        def filter(self, **kwargs):
            if 'project_update_id__in' in kwargs:
                return Query([], lambda: None)
            ids = set(kwargs['inventory_update_id__in'])
            return Query([], lambda: [events.pop(pk, None) for pk in ids])

    class Event:
        objects = EventManager()

    class ProjectUpdate:
        objects = ProjectManager()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'project_update_id')

    class InventoryUpdate:
        objects = InventoryManager()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'inventory_update_id')

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'JHS_CHUNK_SIZE': 1000,
        'ProjectUpdate': ProjectUpdate,
        'InventoryUpdate': InventoryUpdate,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=ProjectUpdate, cutoff=cutoff, dry_run=dry_run)

    assert metadata.delete() == (4, 2)
    assert set(projects) == set(range(1, 7))
    assert set(inventories) == set(range(101, 107))
    assert set(events) == set(inventories)


def test_sql_server_orphan_reclamation_deletes_only_expired_parentless_events():
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    old, recent = cutoff - timedelta(days=1), cutoff + timedelta(days=1)
    jobs = {2}  # an existing, potentially active job
    events = {1: (2, old), 2: (9, old), 3: (9, recent), 4: (None, old)}

    class OuterRef:
        def __init__(self, name):
            self.name = name

    class Exists:
        def __init__(self, parent_query):
            self.parent_query = parent_query

        def __invert__(self):
            return self

    class JobManager:
        def filter(self, **kwargs):
            assert isinstance(kwargs['pk'], OuterRef)
            assert kwargs['pk'].name == 'job_id'
            return jobs

    class EventQuery:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args, **kwargs):
            if kwargs:
                if 'job_created__lt' in kwargs:
                    assert kwargs['job_created__lt'] == cutoff
                    return EventQuery({pk: row for pk, row in self.rows.items() if row[1] < cutoff})
                assert set(kwargs) == {'pk__gte', 'pk__lt'}, kwargs
                return EventQuery({pk: row for pk, row in self.rows.items() if kwargs['pk__gte'] <= pk < kwargs['pk__lt']})
            assert len(args) == 1
            assert isinstance(args[0], Exists)
            return EventQuery({pk: row for pk, row in self.rows.items() if row[0] not in args[0].parent_query})

        def aggregate(self, **kwargs):
            if not self.rows:
                return {'min': None, 'max': None}
            return {'min': min(self.rows), 'max': max(self.rows)}

        def delete(self):
            for pk in self.rows:
                del events[pk]
            return len(self.rows), {}

    class Event:
        objects = EventQuery(events)

    class JobClass:
        objects = JobManager()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'job_id')

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': type('ProjectUpdate', (), {}),
        'JHS_CHUNK_SIZE': 1000,
        'MSSQL_ORPHAN_PK_WINDOW': 10,
        'OuterRef': OuterRef,
        'Exists': Exists,
        'transaction': SimpleNamespace(atomic=nullcontext),
        'Min': Min,
        'Max': Max,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=JobClass, cutoff=cutoff, dry_run=False)

    metadata.delete_mssql_orphan_events()

    assert events == {1: (2, old), 3: (9, recent)}
    assert metadata.orphan_events_deleted_count == 2


def test_sql_server_orphan_reclamation_commits_per_pk_window():
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    old = cutoff - timedelta(days=1)
    events = {1: (9, old), 5: (9, old)}  # pk gap: the middle window matches nothing
    effects = []

    class Atomic:
        def __enter__(self):
            effects.append('transaction begin')

        def __exit__(self, *exc):
            effects.append('transaction commit')
            return False

    class OuterRef:
        def __init__(self, name):
            self.name = name

    class Exists:
        def __init__(self, parent_query):
            self.parent_query = parent_query

        def __invert__(self):
            return self

    class JobManager:
        def filter(self, **kwargs):
            return set()  # every old event is an orphan

    class EventQuery:
        def __init__(self, rows, window=None):
            self.rows = rows
            self.window = window

        def filter(self, *args, **kwargs):
            if 'job_created__lt' in kwargs:
                return EventQuery(self.rows)
            if kwargs:
                return EventQuery(
                    {pk: row for pk, row in self.rows.items() if kwargs['pk__gte'] <= pk < kwargs['pk__lt']}, (kwargs['pk__gte'], kwargs['pk__lt'])
                )
            return EventQuery(self.rows)

        def aggregate(self, **kwargs):
            return {'min': min(self.rows), 'max': max(self.rows)}

        def delete(self):
            effects.append(f'delete {self.window}')
            for pk in self.rows:
                del events[pk]
            return len(self.rows), {}

    class Event:
        objects = EventQuery(events)

    class JobClass:
        objects = JobManager()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'job_id')

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': type('ProjectUpdate', (), {}),
        'JHS_CHUNK_SIZE': 1000,
        'MSSQL_ORPHAN_PK_WINDOW': 2,
        'OuterRef': OuterRef,
        'Exists': Exists,
        'transaction': SimpleNamespace(atomic=Atomic),
        'Min': Min,
        'Max': Max,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=JobClass, cutoff=cutoff, dry_run=False)

    metadata.delete_mssql_orphan_events()

    # Windows advance by pk range — not rowcount — so the table is
    # traversed exactly once, and every window commits before the next one
    # starts (the empty middle window included).
    assert effects == [
        'transaction begin',
        'delete (1, 3)',
        'transaction commit',
        'transaction begin',
        'delete (3, 5)',
        'transaction commit',
        'transaction begin',
        'delete (5, 7)',
        'transaction commit',
    ]
    assert events == {}
    assert metadata.orphan_events_deleted_count == 2


def test_sql_server_orphan_reclamation_dry_run_estimates_without_deleting():
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    old, recent = cutoff - timedelta(days=1), cutoff + timedelta(days=1)
    events = {1: (9, old), 2: (9, recent)}
    logger = MagicMock()

    class OuterRef:
        def __init__(self, name):
            self.name = name

    class Exists:
        def __init__(self, parent_query):
            self.parent_query = parent_query

        def __invert__(self):
            return self

    class JobManager:
        def filter(self, **kwargs):
            return set()

    class EventQuery:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args, **kwargs):
            if 'job_created__lt' in kwargs:
                return EventQuery({pk: row for pk, row in self.rows.items() if row[1] < kwargs['job_created__lt']})
            if kwargs:
                pytest.fail('dry run must not window or delete')
            return EventQuery(self.rows)

        def aggregate(self, **kwargs):
            pytest.fail('dry run must not query table bounds')

        def count(self):
            return len(self.rows)

        def delete(self):
            pytest.fail('dry run must not delete')

    class Event:
        objects = EventQuery(events)

    class JobClass:
        objects = JobManager()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'job_id')

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': type('ProjectUpdate', (), {}),
        'JHS_CHUNK_SIZE': 1000,
        'MSSQL_ORPHAN_PK_WINDOW': 10,
        'OuterRef': OuterRef,
        'Exists': Exists,
        'transaction': SimpleNamespace(atomic=nullcontext),
        'Min': Min,
        'Max': Max,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=logger, job_class=JobClass, cutoff=cutoff, dry_run=True)

    metadata.delete_mssql_orphan_events()

    assert events == {1: (9, old), 2: (9, recent)}
    assert metadata.orphan_events_deleted_count == 1
    call = logger.log.call_args
    assert call.args[0] == 99
    assert call.args[2] == 1


def test_orphan_pk_window_stays_below_lock_escalation_threshold():
    # A fully dense window acquires one key lock per row plus intent
    # locks, and SQL Server escalates to a table lock at ~5,000 locks on
    # one object (intent locks count toward the trigger, and builds
    # differ between >= and >). Dense windows are the common case —
    # event pks are identity-sequential — so the window must sit below
    # the trigger with real margin, or reclamation escalates and blocks
    # the callback receiver's concurrent event inserts.
    source = (MAIN / 'management' / 'commands' / 'cleanup_jobs.py').read_text()
    window = next(
        node.value.value
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign) and any(getattr(target, 'id', None) == 'MSSQL_ORPHAN_PK_WINDOW' for target in node.targets)
    )
    assert window < 5_000


def test_sql_server_orphan_reclamation_logs_real_run_summary():
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    old = cutoff - timedelta(days=1)
    events = {1: (9, old), 2: (9, old)}
    logger = MagicMock()

    class OuterRef:
        def __init__(self, name):
            self.name = name

    class Exists:
        def __init__(self, parent_query):
            self.parent_query = parent_query

        def __invert__(self):
            return self

    class JobManager:
        def filter(self, **kwargs):
            return set()  # every old event is an orphan

    class EventQuery:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args, **kwargs):
            if 'job_created__lt' in kwargs:
                return EventQuery(self.rows)
            if kwargs:
                return EventQuery({pk: row for pk, row in self.rows.items() if kwargs['pk__gte'] <= pk < kwargs['pk__lt']})
            return EventQuery(self.rows)

        def aggregate(self, **kwargs):
            return {'min': min(self.rows), 'max': max(self.rows)}

        def delete(self):
            deleted = [pk for pk in self.rows if pk in events]
            for pk in deleted:
                del events[pk]
            return len(deleted), {}

    class Event:
        objects = EventQuery(events)

    class JobClass:
        objects = JobManager()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'job_id')

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': type('ProjectUpdate', (), {}),
        'JHS_CHUNK_SIZE': 1000,
        'MSSQL_ORPHAN_PK_WINDOW': 10,
        'OuterRef': OuterRef,
        'Exists': Exists,
        'transaction': SimpleNamespace(atomic=nullcontext),
        'Min': Min,
        'Max': Max,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=logger, job_class=JobClass, cutoff=cutoff, dry_run=False)

    metadata.delete_mssql_orphan_events()

    # A real run must surface the total it reclaimed at the summary
    # level, mirroring the dry-run estimate: the only other lines are
    # per-window debug, invisible at default verbosity, so under-delivery
    # (e.g. a wrong parent-key mapping deleting nothing) would otherwise
    # be silent.
    logger.log.assert_any_call(99, '%d orphan %s row(s) reclaimed.', 2, 'Event')
    assert metadata.orphan_events_deleted_count == 2
    assert events == {}


def test_sql_server_delete_mssql_events_skips_empty_job_selection_without_logging():
    class Event:
        @staticmethod
        def filter(**kwargs):
            pytest.fail('no event queries may run without selected jobs')

    class JobClass:
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'job_id')

    namespace = {'connection': SimpleNamespace(vendor='microsoft'), 'Job': object, 'ProjectUpdate': type('ProjectUpdate', (), {}), 'JHS_CHUNK_SIZE': 1000}
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=JobClass, cutoff=None, dry_run=False)
    metadata.jobs_pk_list = []

    metadata.delete_mssql_events()

    assert metadata.events_deleted_count == 0
    metadata.logger.log.assert_not_called()


def test_sql_server_orphan_reclamation_skips_empty_event_tables():
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)

    class OuterRef:
        def __init__(self, name):
            self.name = name

    class Exists:
        def __init__(self, parent_query):
            self.parent_query = parent_query

        def __invert__(self):
            return self

    class JobManager:
        def filter(self, **kwargs):
            return set()

    class EventQuery:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args, **kwargs):
            if 'job_created__lt' in kwargs:
                return EventQuery(self.rows)
            if kwargs:
                pytest.fail('empty tables must not be windowed')
            return EventQuery(self.rows)

        def aggregate(self, **kwargs):
            return {'min': None, 'max': None}

        def delete(self):
            pytest.fail('empty tables must not be deleted')

    class Event:
        objects = EventQuery({})

    class JobClass:
        objects = JobManager()
        event_class = Event
        event_parent_key = classmethod(lambda cls: 'job_id')

    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'ProjectUpdate': type('ProjectUpdate', (), {}),
        'JHS_CHUNK_SIZE': 1000,
        'MSSQL_ORPHAN_PK_WINDOW': 10,
        'OuterRef': OuterRef,
        'Exists': Exists,
        'transaction': SimpleNamespace(atomic=nullcontext),
        'Min': Min,
        'Max': Max,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=JobClass, cutoff=cutoff, dry_run=False)

    assert metadata.delete_mssql_orphan_events() == 0
    assert metadata.orphan_events_deleted_count == 0


def test_orphan_retention_builds_correlated_delete_without_job_id_parameters():
    """Compile the real Django query without creating or accessing any tables."""
    if not apps.ready:
        django.setup()
    state = ProjectState()
    state.add_model(ModelState('main', 'testjob', [('id', models.AutoField(primary_key=True))]))
    state.add_model(
        ModelState(
            'main',
            'testevent',
            [
                ('id', models.AutoField(primary_key=True)),
                ('job', models.ForeignKey('main.testjob', null=True, on_delete=models.DO_NOTHING)),
                ('job_created', models.DateTimeField()),
            ],
        )
    )
    job_model = state.apps.get_model('main', 'testjob')
    event_model = state.apps.get_model('main', 'testevent')
    job_model.event_class = event_model
    job_model.event_parent_key = classmethod(lambda cls: 'job_id')
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    namespace = {
        'connection': SimpleNamespace(vendor='microsoft'),
        'Job': object,
        'JHS_CHUNK_SIZE': 1000,
        'MSSQL_ORPHAN_PK_WINDOW': 5,
        'OuterRef': models.OuterRef,
        'Exists': models.Exists,
        'transaction': SimpleNamespace(atomic=nullcontext),
        'Min': Min,
        'Max': Max,
    }
    delete_meta = load_definition(MAIN / 'management' / 'commands' / 'cleanup_jobs.py', 'DeleteMeta', namespace)
    metadata = delete_meta(logger=MagicMock(), job_class=job_model, cutoff=cutoff, dry_run=False)
    statements = []

    def capture_delete(queryset):
        query = queryset.query.chain(DeleteQuery)
        statements.append(query.get_compiler(using='default').as_sql())
        return 0, {}

    def fake_aggregate(queryset, **kwargs):
        return {'min': 1, 'max': 10}

    with patch.object(models.QuerySet, 'delete', capture_delete), patch.object(models.QuerySet, 'aggregate', fake_aggregate):
        metadata.delete_mssql_orphan_events()

    # Table bounds (1, 10) with a 5-pk window: exactly two statements,
    # each bounded by a seekable primary-key range instead of one
    # unbounded DELETE over the whole table.
    assert len(statements) == 2
    expected_cutoff = connections['default'].ops.adapt_datetimefield_value(cutoff)
    for (sql, params), (start, end) in zip(statements, ((1, 6), (6, 11))):
        # Microsoft SQL Server uses brackets around identifiers instead of double quotes.
        unquoted_sql = sql.replace('"', '').replace('[', '').replace(']', '')
        assert 'NOT EXISTS' in unquoted_sql
        assert re.search(r'FROM main_testjob (\w+) WHERE \1\.id = \(main_testevent\.job_id\)', unquoted_sql)
        assert 'main_testevent.job_created < %s' in unquoted_sql
        assert 'main_testevent.id >= %s' in unquoted_sql
        assert 'main_testevent.id < %s' in unquoted_sql
        # cutoff and the constant in EXISTS plus the window bounds —
        # never a list of job IDs.
        assert params == (expected_cutoff, 1, start, end)
