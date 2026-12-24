import pytest

from django.utils.timezone import now

from awx.main.models import Job, JobEvent, JobTemplate, Inventory, Host, JobHostSummary, Project
from awx.api.serializers import HostSerializer


@pytest.mark.django_db
class TestHostSummaryFields:
    """Tests for summary_fields of last_job and last_job_host_summary on HostSerializer."""

    def _setup_host_with_job(self, status='canceled'):
        inventory = Inventory()
        inventory.save()
        host = Host(created=now(), modified=now(), name='test-host', inventory=inventory)
        host.save()

        project = Project(name='test-project')
        project.save()
        jt = JobTemplate(name='test-jt', inventory=inventory, project=project)
        jt.save()

        job = Job(inventory=inventory, job_template=jt, status=status)
        if status in ('successful', 'failed', 'canceled', 'error'):
            job.finished = now()
        if status == 'canceled':
            job.canceled_on = now()
        job.save()

        host_map = {host.name: host.id}
        JobEvent.create_from_data(
            job_id=job.pk,
            parent_uuid='abc123',
            event='playbook_on_stats',
            event_data={
                'ok': {host.name: 1},
                'changed': {},
                'dark': {},
                'failures': {},
                'ignored': {},
                'processed': {},
                'rescued': {},
                'skipped': {},
            },
            host_map=host_map,
        ).save()

        summary = JobHostSummary.objects.filter(host=host, job=job).first()

        return host, job, summary

    def test_last_job_summary_fields_canceled_job(self):
        host, job, summary = self._setup_host_with_job(status='canceled')

        serializer = HostSerializer()
        d = serializer.get_summary_fields(host)

        assert 'last_job' in d
        last_job = d['last_job']

        expected_keys = {'id', 'name', 'description', 'finished', 'status', 'failed', 'canceled_on', 'job_template_id', 'job_template_name'}
        assert set(last_job.keys()) == expected_keys, f"Unexpected last_job keys: {set(last_job.keys())}"
        assert last_job['id'] == job.id
        assert last_job['status'] == 'canceled'
        assert last_job['canceled_on'] == job.canceled_on
        assert last_job['job_template_id'] == job.job_template.id
        assert last_job['job_template_name'] == job.job_template.name

    def test_last_job_summary_fields_successful_job(self):
        host, job, summary = self._setup_host_with_job(status='successful')

        serializer = HostSerializer()
        d = serializer.get_summary_fields(host)

        assert 'last_job' in d
        last_job = d['last_job']

        expected_keys = {'id', 'name', 'description', 'finished', 'status', 'failed', 'job_template_id', 'job_template_name'}
        assert set(last_job.keys()) == expected_keys, f"Unexpected last_job keys: {set(last_job.keys())}"
        assert last_job['id'] == job.id
        assert last_job['status'] == 'successful'
        assert 'canceled_on' not in last_job, "canceled_on should not appear when None"

    def test_last_job_host_summary_fields(self):
        host, job, summary = self._setup_host_with_job(status='successful')

        serializer = HostSerializer()
        d = serializer.get_summary_fields(host)

        assert 'last_job_host_summary' in d
        last_jhs = d['last_job_host_summary']

        assert last_jhs['id'] == summary.id
        assert 'failed' in last_jhs

    def test_no_summary_fields_without_job(self):
        inventory = Inventory()
        inventory.save()
        host = Host(created=now(), modified=now(), name='lonely-host', inventory=inventory)
        host.save()

        serializer = HostSerializer()
        d = serializer.get_summary_fields(host)

        assert 'last_job' not in d
        assert 'last_job_host_summary' not in d


@pytest.mark.django_db
def test_job_host_summary_bulk_create_ignore_conflicts_mixed_batch():
    inventory = Inventory.objects.create(name='jhs-inv')
    job = Job.objects.create(inventory=inventory, name='jhs-job')
    ts = now()  # bulk_create bypasses save(), so timestamps are set explicitly like the production call site
    existing = JobHostSummary.objects.create(job=job, host_name='existing', ok=7)
    existing_pk = existing.pk

    JobHostSummary.objects.bulk_create(
        [
            JobHostSummary(created=ts, modified=ts, job=job, host_name='existing', ok=99),
            JobHostSummary(created=ts, modified=ts, job=job, host_name='new1', ok=1),
            JobHostSummary(created=ts, modified=ts, job=job, host_name='new2', ok=2),
        ],
        ignore_conflicts=True,
    )

    assert sorted(JobHostSummary.objects.filter(job=job).values_list('host_name', flat=True)) == ['existing', 'new1', 'new2']
    # pre-existing row is the same row (not deleted and re-inserted) and unchanged
    row = JobHostSummary.objects.get(job=job, host_name='existing')
    assert (row.pk, row.ok) == (existing_pk, 7)
