from datetime import datetime, timedelta, timezone
from uuid import uuid4
from unittest.mock import Mock, patch

import pytest
import psycopg

from django.utils.timezone import now
from django.db import IntegrityError, connection, transaction

from ansible_base.lib.utils.bulk import bulk_create_ignoring_conflicts
from awx.main.dispatch.worker.callback import CallbackBrokerWorker
from awx.main.models import AdHocCommandEvent, InventoryUpdateEvent, JobEvent, ProjectUpdateEvent, SystemJobEvent
from awx.main.utils.common import create_partition, table_exists

EVENT_CLASSES = [JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, SystemJobEvent]


def test_table_when_it_exists():
    with connection.cursor() as cursor:
        assert table_exists(cursor, 'main_job')


def test_table_when_it_does_not_exists():
    with connection.cursor() as cursor:
        assert not table_exists(cursor, 'main_not_a_table_check')


def test_create_partition_race_condition(mocker):
    mocker.patch('awx.main.utils.common.table_exists', return_value=False)

    create_partition('main_jobevent', start=now() - timedelta(days=2))
    create_partition('main_jobevent', start=now() - timedelta(days=2))


def _indexdef(index_name):
    with connection.cursor() as cursor:
        cursor.execute('SELECT indexdef FROM pg_indexes WHERE indexname = %s', [index_name])
        row = cursor.fetchone()
    return row[0] if row else None


@pytest.mark.parametrize('event_class', EVENT_CLASSES)
def test_event_table_has_a_unique_counter_index_for_new_partitions(event_class):
    """A unique (job, job_created, counter) index exists ON ONLY the parent, so partitions created after
    the migration inherit it; partitions that already existed are left alone."""
    table = event_class._meta.db_table
    indexdef = _indexdef(f'{table}_counter_uniq')
    assert indexdef is not None, f'{table} has no unique counter index'
    assert indexdef.startswith(f'CREATE UNIQUE INDEX {table}_counter_uniq ON ONLY public.{table} ')
    assert indexdef.endswith(f'({event_class.JOB_REFERENCE}, job_created, counter)')


def test_a_new_partition_rejects_a_duplicate_event():
    """A partition made by create_partition() gets the unique index on ATTACH, so a replayed event is refused."""
    start = datetime(2031, 1, 1, 5, tzinfo=timezone.utc)  # an hour nothing else creates a partition for
    fields = dict(job_id=1, job_created=start, created=start, modified=start, counter=7, event='runner_on_ok')
    with transaction.atomic():
        create_partition(JobEvent._meta.db_table, start=start)
        JobEvent.objects.create(uuid=str(uuid4()), **fields)
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            JobEvent.objects.create(uuid=str(uuid4()), **fields)
        assert isinstance(raised.value.__cause__, psycopg.errors.UniqueViolation)
        transaction.set_rollback(True)  # leave no partition or rows behind in the dev database


@pytest.mark.parametrize('event_class', EVENT_CLASSES)
@pytest.mark.parametrize('batch_size', [1, 100])
def test_bulk_insert_reports_only_new_events(event_class, batch_size):
    start = datetime(2031, 1, 1, 6, tzinfo=timezone.utc)
    fields = {event_class.JOB_REFERENCE: 1, 'job_created': start, 'created': start, 'modified': start}
    with transaction.atomic():
        create_partition(event_class._meta.db_table, start=start)
        event_class.objects.create(uuid=str(uuid4()), counter=1, **fields)
        events = [event_class(uuid=str(uuid4()), counter=counter, **fields) for counter in [1, 2, 2, 3]]
        events.append(event_class(uuid=str(uuid4()), counter=2, **{**fields, 'job_created': start + timedelta(minutes=1)}))
        inserted = bulk_create_ignoring_conflicts(
            event_class, events, identity_fields=[event_class.JOB_REFERENCE, 'counter', 'job_created'], batch_size=batch_size
        )
        assert [id(e) for e in inserted] == [id(events[1]), id(events[3]), id(events[4])]
        assert all(e.pk and not e._state.adding for e in inserted)
        assert events[0].pk is None and events[2].pk is None
        assert (
            bulk_create_ignoring_conflicts(
                event_class, [event_class(counter=1, **fields)], identity_fields=[event_class.JOB_REFERENCE, 'counter', 'job_created']
            )
            == []
        )
        transaction.set_rollback(True)


def test_bulk_insert_invalid_event_rolls_back_good_events():
    start = datetime(2031, 1, 1, 7, tzinfo=timezone.utc)
    fields = dict(job_id=1, job_created=start, created=start, modified=start)
    with transaction.atomic():
        create_partition(JobEvent._meta.db_table, start=start)
        events = [JobEvent(counter=1, **fields), JobEvent(counter=-2, **fields)]
        with pytest.raises(IntegrityError):
            bulk_create_ignoring_conflicts(JobEvent, events, identity_fields=['job_id', 'counter', 'job_created'], batch_size=1)
        assert not JobEvent.objects.filter(job_id=1, job_created=start).exists()
        assert all(e.pk is None for e in events)
        transaction.set_rollback(True)


def test_callback_isolates_rejected_events():
    start = datetime(2031, 1, 1, 8, tzinfo=timezone.utc)
    fields = dict(job_id=1, job_created=start, created=start, modified=start)
    with transaction.atomic():
        create_partition(JobEvent._meta.db_table, start=start)
        events = [JobEvent(uuid=str(uuid4()), counter=counter, **fields) for counter in [1, -2, 3]]
        worker = CallbackBrokerWorker.__new__(CallbackBrokerWorker)
        worker.subsystem_metrics = Mock()
        worker.buff = {JobEvent: events}
        with patch('awx.main.dispatch.worker.callback.logger') as logger, patch('awx.main.dispatch.worker.callback.emit_event_detail'):
            worker.flush(force=True)
            assert worker.buff[JobEvent] == [events[1]]
            assert events[1]._retry_count == 1
            assert list(JobEvent.objects.filter(job_id=1, job_created=start).order_by('counter').values_list('counter', flat=True)) == [1, 3]
            worker.flush(force=True)
            worker.flush(force=True)
        logger.error.assert_called_once()
        assert logger.error.call_args.args[2:6] == (events[1].uuid, 'job_id', 1, -2)
        assert worker.buff[JobEvent] == []
        transaction.set_rollback(True)


@pytest.mark.parametrize('field', ['stdout', 'task', 'play', 'playbook', 'role'])
def test_callback_recovers_after_postgres_nul_rejection(field):
    start = datetime(2031, 1, 1, 9, tzinfo=timezone.utc)
    with transaction.atomic():
        create_partition(JobEvent._meta.db_table, start=start)
        fields = dict(job_id=1, job_created=start, created=start)
        bad = JobEvent(counter=1, uuid=str(uuid4()), **fields, **{field: 'before\x00after'})
        good = JobEvent(counter=2, uuid=str(uuid4()), event_data={'res': {'value': 'json\x00value'}}, **fields)
        worker = CallbackBrokerWorker.__new__(CallbackBrokerWorker)
        worker.subsystem_metrics = Mock()
        worker.buff = {JobEvent: [bad, good]}
        with patch('awx.main.dispatch.worker.callback.emit_event_detail') as broadcast, patch('awx.main.dispatch.worker.callback.logger') as logger:
            worker.flush(force=True)
            assert worker.buff[JobEvent] == [bad]
            assert bad._retry_count == 1
            broadcast.assert_called_once_with(good)
            assert list(JobEvent.objects.filter(job_id=1, job_created=start).values_list('counter', flat=True)) == [2]
            worker.flush(force=True)
            worker.flush(force=True)
        assert worker.buff[JobEvent] == []
        if field == 'stdout':
            logger.error.assert_not_called()
            assert JobEvent.objects.get(job_id=1, job_created=start, counter=1).stdout == 'beforeafter'
            assert broadcast.call_count == 2
        else:
            logger.error.assert_called_once()
            assert logger.error.call_args.args[2] == bad.uuid
            assert not JobEvent.objects.filter(job_id=1, job_created=start, counter=1).exists()
        transaction.set_rollback(True)


@pytest.mark.parametrize('event_class', EVENT_CLASSES)
def test_callback_matches_serialized_event_identities(event_class):
    start = datetime(2031, 1, 1, 10, tzinfo=timezone.utc)
    payload = {event_class.JOB_REFERENCE: 1, 'counter': 1, 'job_created': start.isoformat(), 'created': start.isoformat(), 'stdout': 'valid output'}
    with transaction.atomic():
        create_partition(event_class._meta.db_table, start=start)
        with patch('awx.main.models.events.analytics_logger'):
            events = [event_class.create_from_data(uuid=str(uuid4()), **payload) for _ in range(2)]
        worker = CallbackBrokerWorker.__new__(CallbackBrokerWorker)
        worker.subsystem_metrics = Mock()
        worker.buff = {event_class: events}
        with patch('awx.main.dispatch.worker.callback.emit_event_detail') as broadcast, patch('awx.main.dispatch.worker.callback.logger'):
            worker.flush(force=True)
            broadcast.assert_called_once_with(events[0])
            assert events[0].pk is not None
            assert events[1].pk is None
            # A singleton replay must also return no rows without a conversion error.
            worker.buff = {event_class: [events[1]]}
            worker.flush(force=True)
            broadcast.assert_called_once_with(events[0])
        assert worker.buff[event_class] == []
        assert event_class.objects.filter(**{event_class.JOB_REFERENCE: 1, 'job_created': start}).count() == 1
        transaction.set_rollback(True)
