import pytest
import time
from contextlib import nullcontext
from unittest import mock
from uuid import uuid4

import redis

from django.db import IntegrityError as DjangoIntegrityError
from django.db import connection, OperationalError
from ansible_base.lib.utils.bulk import bulk_create_ignoring_conflicts
from django.test import TransactionTestCase
from django.utils.timezone import now as tz_now

from awx.main.dispatch.worker.callback import job_stats_wrapup, CallbackBrokerWorker

from awx.main.models.jobs import Job
from awx.main.models.inventory import InventoryUpdate, InventorySource
from awx.main.models.events import InventoryUpdateEvent, JobEvent


@pytest.mark.django_db
def test_wrapup_does_not_send_notifications(mocker):
    job = Job.objects.create(status='running')
    assert job.host_status_counts is None
    mock = mocker.patch('awx.main.models.notifications.JobNotificationMixin.send_notification_templates')
    job_stats_wrapup(job.id)
    job.refresh_from_db()
    assert job.host_status_counts == {}
    mock.assert_not_called()


@pytest.mark.django_db
def test_wrapup_does_send_notifications(mocker):
    job = Job.objects.create(status='successful')
    assert job.host_status_counts is None
    mock = mocker.patch('awx.main.models.notifications.JobNotificationMixin.send_notification_templates')
    job_stats_wrapup(job.id)
    job.refresh_from_db()
    assert job.host_status_counts == {}
    mock.assert_called_once_with('succeeded')


@pytest.mark.django_db
def test_wrapup_skips_notifications_if_already_processed(mocker):
    """Fix 2 (AAP-96718): if host_status_counts is already set, another controller already ran
    stats_wrapup. The second call must not fire a duplicate notification."""
    job = Job.objects.create(status='successful', host_status_counts={'ok': 3})
    notification_mock = mocker.patch('awx.main.models.notifications.JobNotificationMixin.send_notification_templates')
    job_stats_wrapup(job.id)
    notification_mock.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize('wrapup_dispatched', [True, False], ids=['replay-reached-wrapup', 'replay-deduped'])
def test_adopter_finalize_runs_the_hook_a_dead_receiver_skipped(mocker, wrapup_dispatched):
    """The old receiver committed host_status_counts and died before events_processed_hook.
    The job is still running, so it is adopted. The replayed stats event skips the hook because the
    counts are set, and the adopter's finalize runs it, once."""
    from awx.main.tasks.jobs import _finalize_job_run

    job = Job.objects.create(status='running', host_status_counts={'ok': 1}, celery_task_id='adopt-1')
    hook = mocker.patch('awx.main.dispatch.worker.callback.events_processed_hook')
    mocker.patch('awx.main.tasks.jobs.events_processed_hook', hook)
    mocker.patch('awx.main.models.unified_jobs.UnifiedJob.websocket_emit_status')

    job_stats_wrapup(job.id)  # the adopter's replay of playbook_on_stats
    hook.assert_not_called()
    job.refresh_from_db()
    assert job.host_status_counts == {'ok': 1}, 'the replay must keep the counts the old receiver saved'

    callback = mock.Mock(wrapup_event_dispatched=wrapup_dispatched)
    callback.get_delayed_update_fields.return_value = {}
    # as receptor.py's adoption finalize calls it
    _finalize_job_run(Job, job.pk, callback, 'successful', owner_task_id='adopt-1', _required_status='running')

    hook.assert_called_once()
    assert hook.call_args[0][0].pk == job.pk


@pytest.mark.django_db
def test_read_survives_a_redis_connection_error():
    # 5.17 Redis restart across the cluster. A worker mid-blpop when Redis restarts must not
    # crash: it logs, backs off, and returns FLUSH so the dispatcher's main loop keeps running
    # and retries on the next read instead of losing the whole callback receiver.
    worker = CallbackBrokerWorker.__new__(CallbackBrokerWorker)
    worker.queue_name = 'callback_tasks'
    worker.redis = mock.Mock()
    worker.redis.blpop.side_effect = redis.exceptions.ConnectionError('Connection refused')

    with mock.patch('time.sleep'), mock.patch.object(CallbackBrokerWorker, 'record_statistics') as record_stats:
        assert worker.read() == {'event': 'FLUSH'}

    record_stats.assert_not_called()  # has_redis_error skips the statistics path


class TestCallbackBrokerWorker(TransactionTestCase):
    @pytest.fixture(autouse=True)
    def turn_off_websockets_and_redis(self, fake_redis):
        with mock.patch('awx.main.dispatch.worker.callback.emit_event_detail', lambda *a, **kw: None):
            yield

    def event_create_kwargs(self):
        inventory_update = InventoryUpdate.objects.create(source='file', inventory_source=InventorySource.objects.create(source='file'))
        return dict(inventory_update=inventory_update, created=inventory_update.created)

    def test_flush_with_valid_event(self):
        worker = CallbackBrokerWorker()
        events = [InventoryUpdateEvent(uuid=str(uuid4()), **self.event_create_kwargs())]
        worker.buff = {InventoryUpdateEvent: events}
        worker.flush(force=True)
        assert worker.buff.get(InventoryUpdateEvent, []) == []
        assert InventoryUpdateEvent.objects.filter(uuid=events[0].uuid).count() == 1

    def test_flush_with_serialized_command_event(self):
        job = self.event_create_kwargs()['inventory_update']
        event = InventoryUpdateEvent.create_from_data(
            inventory_update_id=job.pk, counter=1, created=job.created.isoformat(), job_created=job.created.isoformat(), stdout='valid output'
        )
        assert isinstance(event.job_created, str)
        worker = CallbackBrokerWorker()
        worker.buff = {InventoryUpdateEvent: [event]}
        with mock.patch('awx.main.dispatch.worker.callback.emit_event_detail') as broadcast:
            worker.flush(force=True)
        broadcast.assert_called_once_with(event)
        assert event.pk is not None
        assert worker.buff[InventoryUpdateEvent] == []
        assert InventoryUpdateEvent.objects.get(pk=event.pk).job_created == job.created

    def test_flush_with_invalid_event(self):
        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        events = [
            InventoryUpdateEvent(uuid=str(uuid4()), stdout='good1', **kwargs),
            InventoryUpdateEvent(uuid=str(uuid4()), stdout='bad', counter=-2, **kwargs),
            InventoryUpdateEvent(uuid=str(uuid4()), stdout='good2', **kwargs),
        ]
        worker.buff = {InventoryUpdateEvent: events.copy()}

        # SQLite ignores CHECK failures with INSERT OR IGNORE; emulate PostgreSQL rejection.
        def reject_invalid(model, batch, **options):
            if any(e.counter < 0 for e in batch):
                raise DjangoIntegrityError('bad counter')
            return bulk_create_ignoring_conflicts(model, batch, **options)

        batch_failure = (
            mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', side_effect=reject_invalid)
            if connection.vendor == 'sqlite'
            else nullcontext()
        )
        with batch_failure, mock.patch.object(InventoryUpdateEvent, 'save') as save:
            worker.flush(force=True)
        save.assert_not_called()
        assert InventoryUpdateEvent.objects.filter(uuid__in=[events[0].uuid, events[2].uuid]).count() == 2
        assert worker.buff == {InventoryUpdateEvent: [events[1]]}
        assert events[1]._retry_count == 1

    def test_duplicate_key_not_saved_twice(self):
        worker = CallbackBrokerWorker()
        events = [InventoryUpdateEvent(uuid=str(uuid4()), **self.event_create_kwargs())]
        worker.buff = {InventoryUpdateEvent: events.copy()}
        worker.flush(force=True)

        # put current saved event in buffer (error case)
        worker.buff = {InventoryUpdateEvent: [InventoryUpdateEvent.objects.get(uuid=events[0].uuid)]}
        worker.last_flush = time.time() - 2.0
        # A loaded instance has a preassigned PK; reject it without attempting a model save.
        for _ in range(worker.INDIVIDUAL_EVENT_RETRIES):
            worker.flush(force=True)
        assert InventoryUpdateEvent.objects.filter(uuid=events[0].uuid).count() == 1
        assert worker.buff.get(InventoryUpdateEvent, []) == []

    def test_give_up_on_bad_event(self):
        worker = CallbackBrokerWorker()
        events = [InventoryUpdateEvent(uuid=str(uuid4()), counter=-2, **self.event_create_kwargs())]
        worker.buff = {InventoryUpdateEvent: events.copy()}

        batch_failure = (
            mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', side_effect=DjangoIntegrityError('bad counter'))
            if connection.vendor == 'sqlite'
            else nullcontext()
        )
        with batch_failure, mock.patch.object(worker, 'subsystem_metrics') as metrics, mock.patch('awx.main.dispatch.worker.callback.logger') as logger:
            for attempt in range(worker.INDIVIDUAL_EVENT_RETRIES):
                worker.flush(force=True)
                assert events[0]._retry_count == attempt + 1
        logger.error.assert_called_once()
        assert logger.error.call_args.args[2:6] == (events[0].uuid, 'inventory_update_id', events[0].inventory_update_id, -2)
        metrics.inc.assert_any_call('callback_receiver_events_in_memory', -1)

        # Could not save, should be logged, and buffer should be cleared
        assert worker.buff.get(InventoryUpdateEvent, []) == []
        assert InventoryUpdateEvent.objects.filter(uuid=events[0].uuid).count() == 0  # sanity

    def test_flush_ignores_duplicate_job_counter(self):
        """A duplicate reported by the shared bulk utility must not remain buffered."""
        job = Job.objects.create(status='running')
        created_ts = tz_now()

        worker = CallbackBrokerWorker()
        duplicate = JobEvent(job=job, counter=1, job_created=created_ts, uuid=str(uuid4()), created=created_ts)
        worker.buff = {JobEvent: [duplicate]}

        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', return_value=[]):
            worker.flush(force=True)

        assert worker.buff.get(JobEvent, []) == [], "duplicate event must not remain in buffer"

    def test_flush_finishes_the_stats_wrapup_of_a_replayed_stats_event(self):
        """A receiver that died after storing the stats event but before the wrapup never ran
        it, so the replay hits the unique constraint and must complete the wrapup."""
        job = Job.objects.create(status='running')
        created_ts = tz_now()

        worker = CallbackBrokerWorker()
        duplicate = JobEvent(job=job, counter=1, job_created=created_ts, uuid=str(uuid4()), created=created_ts, event='playbook_on_stats')
        worker.buff = {JobEvent: [duplicate]}

        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', return_value=[]):
            with mock.patch('awx.main.dispatch.worker.callback.job_stats_wrapup') as wrapup:
                worker.flush(force=True)

        wrapup.assert_called_once_with(job.id, event=duplicate)
        assert worker.buff.get(JobEvent, []) == []

    def test_bulk_duplicates_leave_buffer_and_wrap_up_without_broadcast(self):
        worker = CallbackBrokerWorker()
        kwargs = dict(job=Job.objects.create(status='running'), created=tz_now())
        duplicate = JobEvent(event=JobEvent.WRAPUP_EVENT, **kwargs)
        worker.buff = {JobEvent: [duplicate]}
        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', return_value=[]) as insert:
            with mock.patch('awx.main.dispatch.worker.callback.job_stats_wrapup') as wrapup:
                with mock.patch('awx.main.dispatch.worker.callback.emit_event_detail') as broadcast:
                    with mock.patch.object(worker, 'subsystem_metrics') as metrics:
                        worker.flush(force=True)
        insert.assert_called_once_with(JobEvent, [duplicate], identity_fields=['job_id', 'counter', 'job_created'])
        wrapup.assert_called_once_with(duplicate.job_id, event=duplicate)
        broadcast.assert_not_called()
        metrics.inc.assert_any_call('callback_receiver_events_in_memory', -1)
        assert worker.buff[JobEvent] == []

    def test_mixed_duplicate_batch_only_broadcasts_inserted_objects(self):
        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        duplicate = InventoryUpdateEvent(counter=1, **kwargs)
        inserted = InventoryUpdateEvent(counter=2, **kwargs)
        worker.buff = {InventoryUpdateEvent: [duplicate, inserted]}
        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', return_value=[inserted]):
            with mock.patch('awx.main.dispatch.worker.callback.emit_event_detail') as broadcast:
                with mock.patch.object(worker, 'subsystem_metrics') as metrics:
                    worker.flush(force=True)
        broadcast.assert_called_once_with(inserted)
        metrics.inc.assert_any_call('callback_receiver_events_insert_db', 1)

    def test_event_without_created_does_not_divide_by_zero(self):
        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        kwargs['created'] = None
        event = InventoryUpdateEvent(**kwargs)
        worker.buff = {InventoryUpdateEvent: [event]}
        worker.flush(force=True)
        assert event.pk is not None
        assert worker.buff[InventoryUpdateEvent] == []

    def test_flush_with_empty_buffer(self):
        worker = CallbackBrokerWorker()
        worker.buff = {InventoryUpdateEvent: []}
        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts') as flush_mock:
            worker.flush()
        flush_mock.assert_not_called()

    def test_postgres_invalid_NUL_char(self):
        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        bad = InventoryUpdateEvent(uuid=str(uuid4()), stdout="before\x00after", **kwargs)
        good = InventoryUpdateEvent(uuid=str(uuid4()), stdout='good', **kwargs)
        worker.buff = {InventoryUpdateEvent: [bad, good]}

        def reject_nul(model, events, **options):
            if any('\x00' in e.stdout for e in events):
                raise ValueError('PostgreSQL text cannot contain NUL')
            return bulk_create_ignoring_conflicts(model, events, **options)

        nul_failure = (
            mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', side_effect=reject_nul)
            if connection.vendor == 'sqlite'
            else nullcontext()
        )
        with nul_failure as insert, mock.patch('awx.main.dispatch.worker.callback.logger') as logger:
            worker.flush(force=True)
            if connection.vendor == 'sqlite':
                assert insert.call_count == 3  # whole batch, bad singleton, good singleton
            assert worker.buff[InventoryUpdateEvent] == [bad]
            assert bad.stdout == 'beforeafter'
            assert bad._retry_count == 1
            assert not InventoryUpdateEvent.objects.filter(uuid=bad.uuid).exists()
            assert InventoryUpdateEvent.objects.filter(uuid=good.uuid).exists()
            worker.flush(force=True)
        logger.error.assert_not_called()
        assert worker.buff[InventoryUpdateEvent] == []
        assert InventoryUpdateEvent.objects.get(uuid=bad.uuid).stdout == 'beforeafter'

    def test_connection_failure_after_partial_progress(self):
        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        good, bad, pending = [InventoryUpdateEvent(counter=i, stdout='bad\x00' if i == 1 else 'good', **kwargs) for i in range(3)]
        worker.buff = {InventoryUpdateEvent: [good, bad, pending]}
        with (
            mock.patch(
                'awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts',
                side_effect=[ValueError('NUL'), [good], ValueError('NUL'), OperationalError('connection lost')],
            ) as insert,
            mock.patch('awx.main.dispatch.worker.callback.emit_event_detail') as broadcast,
        ):
            with pytest.raises(OperationalError):
                worker.flush(force=True)
        assert insert.call_count == 4
        broadcast.assert_called_once_with(good)
        assert worker.buff[InventoryUpdateEvent] == [bad, pending]
        assert bad.stdout == 'bad'
        assert bad._retry_count == 1
        assert not hasattr(pending, '_retry_count')

    def test_four_way_split_only_inspects_failed_singletons(self):
        class UnscannableStdout(str):
            def __contains__(self, value):
                raise AssertionError('successful stdout must not be scanned')

        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        events = [InventoryUpdateEvent(counter=i, stdout=UnscannableStdout('good'), **kwargs) for i in range(64)]
        for index in (6, 53):
            events[index].stdout = 'bad\x00'
        worker.buff = {InventoryUpdateEvent: events}
        calls = []

        def insert(model, batch, **options):
            calls.append([e.counter for e in batch])
            if any(e.counter in (6, 53) for e in batch):
                raise ValueError('NUL')
            return batch

        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', side_effect=insert):
            with mock.patch.object(InventoryUpdateEvent, 'save') as save:
                worker.flush(force=True)
        save.assert_not_called()
        assert calls[0] == list(range(64))
        assert [batch for batch in calls if len(batch) == 16] == [list(range(i, i + 16)) for i in range(0, 64, 16)]
        assert worker.buff[InventoryUpdateEvent] == [events[6], events[53]]
        assert all(e._retry_count == 1 and e.stdout == 'bad' for e in worker.buff[InventoryUpdateEvent])
        # Only the first singleton failure may inspect stdout.
        for event in worker.buff[InventoryUpdateEvent]:
            event.stdout = UnscannableStdout(event.stdout)
        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', side_effect=ValueError('still invalid')):
            worker.flush(force=True)
        assert all(e._retry_count == 2 for e in worker.buff[InventoryUpdateEvent])

    def test_connection_failure_keeps_events_buffered(self):
        worker = CallbackBrokerWorker()
        event = InventoryUpdateEvent(**self.event_create_kwargs())
        worker.buff = {InventoryUpdateEvent: [event]}
        with mock.patch('awx.main.dispatch.worker.callback.bulk_create_ignoring_conflicts', side_effect=OperationalError('connection lost')):
            with pytest.raises(OperationalError):
                worker.flush(force=True)
        assert worker.buff[InventoryUpdateEvent] == [event]
