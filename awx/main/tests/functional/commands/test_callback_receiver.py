import pytest
import time
from unittest import mock
from uuid import uuid4

import redis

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

    def job_event_body(self, job, job_created, counter, uuid, event='runner_on_ok'):
        """A plain dict exactly as a JobEvent body arrives off redis for perform_work()."""
        return {
            'job_id': job.id,
            'job_created': job_created,
            'counter': counter,
            'uuid': uuid,
            'event': event,
            'created': tz_now(),
            'stdout': f'line {counter}',
            'start_line': counter - 1,
            'end_line': counter,
        }

    def test_perform_work_saves_each_distinct_event_once_dropping_duplicates(self):
        """End-to-end dedup through the real entry point. Several real event bodies -- including a
        duplicate (same job_id + job_created + counter, different uuid) -- are fed to
        perform_work(), a real FLUSH persists them, and the database must hold each distinct event
        exactly once with the duplicate discarded. No save/bulk_create/IntegrityError mocking:
        the (job, job_created, counter) unique index does the dedup, as it does in production."""
        job = Job.objects.create(status='running')
        job_created = tz_now()
        worker = CallbackBrokerWorker()

        uuid_first = str(uuid4())
        # three distinct events plus a duplicate of counter=1 (same job_created, different uuid)
        worker.perform_work(self.job_event_body(job, job_created, counter=1, uuid=uuid_first))
        worker.perform_work(self.job_event_body(job, job_created, counter=2, uuid=str(uuid4())))
        worker.perform_work(self.job_event_body(job, job_created, counter=3, uuid=str(uuid4())))
        worker.perform_work(self.job_event_body(job, job_created, counter=1, uuid=str(uuid4())))  # duplicate

        worker.perform_work({'event': 'FLUSH'})

        saved = JobEvent.objects.filter(job=job)
        assert saved.count() == 3, 'the duplicate event must not be saved a second time'
        assert sorted(saved.values_list('counter', flat=True)) == [1, 2, 3]
        assert JobEvent.objects.filter(uuid=uuid_first).count() == 1, 'first copy of counter=1 wins; the duplicate is dropped'
        assert worker.buff.get(JobEvent, []) == [], 'the dropped duplicate must not linger in the buffer'

    def test_flush_with_valid_event(self):
        worker = CallbackBrokerWorker()
        events = [InventoryUpdateEvent(uuid=str(uuid4()), **self.event_create_kwargs())]
        worker.buff = {InventoryUpdateEvent: events}
        worker.flush(force=True)
        assert worker.buff.get(InventoryUpdateEvent, []) == []
        assert InventoryUpdateEvent.objects.filter(uuid=events[0].uuid).count() == 1

    def test_flush_with_invalid_event(self):
        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        events = [
            InventoryUpdateEvent(uuid=str(uuid4()), stdout='good1', **kwargs),
            InventoryUpdateEvent(uuid=str(uuid4()), stdout='bad', counter=-2, **kwargs),
            InventoryUpdateEvent(uuid=str(uuid4()), stdout='good2', **kwargs),
        ]
        worker.buff = {InventoryUpdateEvent: events.copy()}
        worker.flush(force=True)
        assert InventoryUpdateEvent.objects.filter(uuid=events[0].uuid).count() == 1
        assert InventoryUpdateEvent.objects.filter(uuid=events[1].uuid).count() == 0
        assert InventoryUpdateEvent.objects.filter(uuid=events[2].uuid).count() == 1
        assert worker.buff == {InventoryUpdateEvent: [events[1]]}

    def test_duplicate_key_not_saved_twice(self):
        worker = CallbackBrokerWorker()
        events = [InventoryUpdateEvent(uuid=str(uuid4()), **self.event_create_kwargs())]
        worker.buff = {InventoryUpdateEvent: events.copy()}
        worker.flush(force=True)

        # put current saved event in buffer (error case)
        worker.buff = {InventoryUpdateEvent: [InventoryUpdateEvent.objects.get(uuid=events[0].uuid)]}
        worker.last_flush = time.time() - 2.0
        # here, the bulk_create will fail with UNIQUE constraint violation, but individual saves should resolve it
        worker.flush()
        assert InventoryUpdateEvent.objects.filter(uuid=events[0].uuid).count() == 1
        assert worker.buff.get(InventoryUpdateEvent, []) == []

    def test_give_up_on_bad_event(self):
        worker = CallbackBrokerWorker()
        events = [InventoryUpdateEvent(uuid=str(uuid4()), counter=-2, **self.event_create_kwargs())]
        worker.buff = {InventoryUpdateEvent: events.copy()}

        for i in range(5):
            worker.last_flush = time.time() - 2.0
            worker.flush()

        # Could not save, should be logged, and buffer should be cleared
        assert worker.buff.get(InventoryUpdateEvent, []) == []
        assert InventoryUpdateEvent.objects.filter(uuid=events[0].uuid).count() == 0  # sanity

    def test_flush_finishes_the_stats_wrapup_of_a_replayed_stats_event(self):
        """A receiver that died after storing the stats event but before the wrapup never ran it,
        so when the adopting controller replays the same work unit the duplicate playbook_on_stats
        hits the real (job, job_created, counter) unique index -- and that duplicate path must still
        complete the wrapup. Driven through perform_work with the real index; only job_stats_wrapup
        is observed."""
        job = Job.objects.create(status='running')
        job_created = tz_now()

        worker = CallbackBrokerWorker()
        # First pass: the stats event is stored normally (real wrapup runs here, unobserved).
        worker.perform_work(self.job_event_body(job, job_created, counter=1, uuid=str(uuid4()), event='playbook_on_stats'))
        worker.perform_work({'event': 'FLUSH'})
        assert JobEvent.objects.filter(job=job, counter=1).count() == 1

        # Replay: the same work unit streamed again (same job_created + counter, new uuid). The
        # duplicate collides on the unique index, and the receiver must re-run the wrapup for it.
        worker.perform_work(self.job_event_body(job, job_created, counter=1, uuid=str(uuid4()), event='playbook_on_stats'))
        with mock.patch('awx.main.dispatch.worker.callback.job_stats_wrapup') as wrapup:
            worker.perform_work({'event': 'FLUSH'})

        wrapup.assert_called_once()
        assert wrapup.call_args.args[0] == job.id
        assert JobEvent.objects.filter(job=job, counter=1).count() == 1, 'the replayed stats event must not be stored twice'
        assert worker.buff.get(JobEvent, []) == []

    def test_flush_with_empty_buffer(self):
        worker = CallbackBrokerWorker()
        worker.buff = {InventoryUpdateEvent: []}
        with mock.patch.object(InventoryUpdateEvent.objects, 'bulk_create') as flush_mock:
            worker.flush()
        flush_mock.assert_not_called()

    def test_postgres_invalid_NUL_char(self):
        # In postgres, text fields reject NUL character, 0x00
        # tests use sqlite3 which will not raise an error
        # but we can still test that it is sanitized before saving
        worker = CallbackBrokerWorker()
        kwargs = self.event_create_kwargs()
        events = [InventoryUpdateEvent(uuid=str(uuid4()), stdout="\x00", **kwargs)]
        assert "\x00" in events[0].stdout  # sanity
        worker.buff = {InventoryUpdateEvent: events.copy()}

        with mock.patch.object(InventoryUpdateEvent.objects, 'bulk_create', side_effect=ValueError):
            with mock.patch.object(events[0], 'save', side_effect=ValueError):
                worker.flush(force=True)

            assert "\x00" not in events[0].stdout

            worker.last_flush = time.time() - 2.0
            worker.flush()

            event = InventoryUpdateEvent.objects.get(uuid=events[0].uuid)
            assert "\x00" not in event.stdout
