import datetime
from unittest import mock

from django.utils.timezone import now

from awx.main.management.commands.cleanup_jobs import Command, _pre_delete_job_host_summaries, JHS_CHUNK_SIZE
import pytest

from awx.main.management.commands.cleanup_jobs import _pre_delete_job_host_summaries
from awx.main.models import Host, Inventory, Job, JobHostSummary, Organization


@pytest.fixture
def jobs_with_summaries(db):
    org = Organization.objects.create(name='org')
    inv = Inventory.objects.create(name='inv', organization=org)
    host = Host.objects.create(name='h1', inventory=inv)
    jobs = [Job.objects.create(name=f'job{i}') for i in range(5)]
    for job in jobs:
        JobHostSummary.objects.create(job=job, host=host, host_name=host.name)
    return jobs


@pytest.mark.django_db
class TestPreDeleteJobHostSummaries:
    def test_empty_list_is_noop(self, jobs_with_summaries):
        _pre_delete_job_host_summaries([])
        assert JobHostSummary.objects.count() == len(jobs_with_summaries)

    def test_single_chunk(self, jobs_with_summaries):
        target, survivors = jobs_with_summaries[:3], jobs_with_summaries[3:]
        _pre_delete_job_host_summaries([j.pk for j in target])
        assert not JobHostSummary.objects.filter(job__in=target).exists()
        assert JobHostSummary.objects.filter(job__in=survivors).count() == len(survivors)

    def test_multiple_chunks(self, jobs_with_summaries, monkeypatch):
        monkeypatch.setattr('awx.main.management.commands.cleanup_jobs.JHS_CHUNK_SIZE', 2)
        target, survivors = jobs_with_summaries[:3], jobs_with_summaries[3:]
        logger = mock.MagicMock()
        _pre_delete_job_host_summaries([j.pk for j in target], logger=logger)
        # 3 PKs with chunk size 2 -> 2 chunks
        assert logger.debug.call_count == 2
        assert not JobHostSummary.objects.filter(job__in=target).exists()
        assert JobHostSummary.objects.filter(job__in=survivors).count() == len(survivors)

    def test_logger_called_per_chunk(self, jobs_with_summaries):
        logger = mock.MagicMock()
        _pre_delete_job_host_summaries([j.pk for j in jobs_with_summaries[:3]], logger=logger)
        logger.debug.assert_called_once()

    def test_postgres_uses_raw_array_delete(self, jobs_with_summaries, monkeypatch):
        """On PostgreSQL the historical raw DELETE is preserved verbatim:
        chunked, with the ANY(%s) array binding and no ORM involvement."""
        from awx.main.management.commands import cleanup_jobs

        cursor = mock.MagicMock()
        fake_connection = mock.MagicMock()
        fake_connection.vendor = 'postgresql'
        fake_connection.cursor.return_value.__enter__.return_value = cursor
        monkeypatch.setattr(cleanup_jobs.connection, 'vendor', 'postgresql', raising=False)
        monkeypatch.setattr(cleanup_jobs.connection, 'cursor', fake_connection.cursor)

        job_pks = list(range(1, 1201))  # JHS_CHUNK_SIZE is 1000: two chunks
        _pre_delete_job_host_summaries(job_pks)

        assert cursor.execute.call_count == 2
        first_sql, first_params = cursor.execute.call_args_list[0].args
        assert first_sql == "DELETE FROM main_jobhostsummary WHERE job_id = ANY(%s)"
        assert first_params == [list(range(1, 1001))]
        second_sql, second_params = cursor.execute.call_args_list[1].args
        assert second_sql == "DELETE FROM main_jobhostsummary WHERE job_id = ANY(%s)"
        assert second_params == [list(range(1001, 1201))]
        # the JobHostSummary table itself is untouched on this path
        assert JobHostSummary.objects.filter(job_id__in=job_pks).exists()


class TestDeleteMetaPreDelete:
    """Verify DeleteMeta.delete_jobs() calls _pre_delete_job_host_summaries correctly."""

    @mock.patch('awx.main.management.commands.cleanup_jobs._pre_delete_job_host_summaries')
    def test_called_for_job_class(self, mock_pre_delete):
        from awx.main.management.commands.cleanup_jobs import DeleteMeta
        from awx.main.models import Job

        dm = DeleteMeta(logger=mock.MagicMock(), job_class=Job, cutoff=mock.MagicMock(), dry_run=False)
        dm.jobs_pk_list = [10, 20, 30]

        with mock.patch.object(Job.objects, 'filter') as mock_filter:
            mock_filter.return_value.delete.return_value = (3, {})
            dm.delete_jobs()

        mock_pre_delete.assert_called_once_with([10, 20, 30], dm.logger)

    @mock.patch('awx.main.management.commands.cleanup_jobs._pre_delete_job_host_summaries')
    def test_skipped_for_non_job_class(self, mock_pre_delete):
        from awx.main.management.commands.cleanup_jobs import DeleteMeta
        from awx.main.models import ProjectUpdate

        dm = DeleteMeta(logger=mock.MagicMock(), job_class=ProjectUpdate, cutoff=mock.MagicMock(), dry_run=False)
        dm.jobs_pk_list = [10, 20]

        with mock.patch.object(ProjectUpdate.objects, 'filter') as mock_filter:
            mock_filter.return_value.delete.return_value = (2, {})
            dm.delete_jobs()

        mock_pre_delete.assert_not_called()

    @mock.patch('awx.main.management.commands.cleanup_jobs._pre_delete_job_host_summaries')
    def test_skipped_for_dry_run(self, mock_pre_delete):
        from awx.main.management.commands.cleanup_jobs import DeleteMeta
        from awx.main.models import Job

        dm = DeleteMeta(logger=mock.MagicMock(), job_class=Job, cutoff=mock.MagicMock(), dry_run=True)
        dm.jobs_pk_list = [10, 20]

        dm.delete_jobs()

        mock_pre_delete.assert_not_called()


class TestCleanupJobsCommand:
    def _make_command(self, batch_size=10, dry_run=False):
        cmd = Command()
        cmd.batch_size = batch_size
        cmd.dry_run = dry_run
        cmd.cutoff = now() - datetime.timedelta(days=1)
        cmd.logger = mock.MagicMock()
        return cmd

    def test_empty_gap_batches_no_keyerror(self):
        """Batch windows over ID gaps return (0, {}) — must not raise KeyError."""
        cmd = self._make_command(batch_size=10)

        mock_batch = mock.MagicMock()
        mock_batch.values_list.return_value = []
        mock_batch.delete.return_value = (0, {})

        mock_qs = mock.MagicMock()
        mock_qs.aggregate.return_value = {'min': 2, 'max': 1000}
        mock_qs.filter.return_value = mock_batch

        mock_filter_qs = mock.MagicMock()
        mock_combined = mock.MagicMock()
        mock_combined.count.return_value = 5
        mock_filter_qs.__or__ = mock.Mock(return_value=mock_combined)

        with (
            mock.patch('awx.main.management.commands.cleanup_jobs.Job') as MockJob,
            mock.patch('awx.main.management.commands.cleanup_jobs._pre_delete_job_host_summaries'),
            mock.patch.object(cmd, '_delete_unpartitioned_events'),
        ):
            MockJob.objects.filter.return_value = mock_filter_qs
            MockJob.objects.select_related.return_value.filter.return_value.exclude.return_value = mock_qs
            skipped, deleted = cmd.cleanup_jobs()

        assert skipped == 5
        assert deleted == 0

        agg = mock_qs.aggregate.return_value
        expected_starts = list(range(agg['min'], agg['max'] + 1, cmd.batch_size))
        # Guard against extra or missing filter calls beyond the expected windows
        assert mock_qs.filter.call_count == len(expected_starts)
        for i, start in enumerate(expected_starts):
            kwargs = mock_qs.filter.call_args_list[i].kwargs
            assert kwargs['id__gte'] == start, f"batch {i}: expected id__gte={start}, got {kwargs['id__gte']}"
            assert kwargs['id__lt'] == start + cmd.batch_size, f"batch {i}: expected id__lt={start + cmd.batch_size}, got {kwargs['id__lt']}"

    def test_mixed_batches_sum_correctly(self):
        """Batches returning {} and {'main.Job': N} are summed correctly."""
        cmd = self._make_command(batch_size=10)

        # 3 batches for range(1, 31, 10): first empty, second has 2 jobs, third empty
        mock_batch = mock.MagicMock()
        mock_batch.values_list.return_value = []
        mock_batch.delete.side_effect = [(0, {}), (2, {'main.Job': 2}), (0, {})]

        mock_qs = mock.MagicMock()
        mock_qs.aggregate.return_value = {'min': 1, 'max': 30}
        mock_qs.filter.return_value = mock_batch

        mock_filter_qs = mock.MagicMock()
        mock_combined = mock.MagicMock()
        mock_combined.count.return_value = 0
        mock_filter_qs.__or__ = mock.Mock(return_value=mock_combined)

        with (
            mock.patch('awx.main.management.commands.cleanup_jobs.Job') as MockJob,
            mock.patch('awx.main.management.commands.cleanup_jobs._pre_delete_job_host_summaries'),
            mock.patch.object(cmd, '_delete_unpartitioned_events'),
        ):
            MockJob.objects.filter.return_value = mock_filter_qs
            MockJob.objects.select_related.return_value.filter.return_value.exclude.return_value = mock_qs
            skipped, deleted = cmd.cleanup_jobs()

        assert deleted == 2

        assert mock_qs.filter.call_args_list == [
            mock.call(id__gte=1, id__lt=11),
            mock.call(id__gte=11, id__lt=21),
            mock.call(id__gte=21, id__lt=31),
        ]

    def test_no_eligible_jobs_skips_loop(self):
        """When aggregate returns min=None the batch loop is skipped entirely."""
        cmd = self._make_command()

        mock_qs = mock.MagicMock()
        mock_qs.aggregate.return_value = {'min': None, 'max': None}

        mock_filter_qs = mock.MagicMock()
        mock_combined = mock.MagicMock()
        mock_combined.count.return_value = 10
        mock_filter_qs.__or__ = mock.Mock(return_value=mock_combined)

        with (
            mock.patch('awx.main.management.commands.cleanup_jobs.Job') as MockJob,
            mock.patch('awx.main.management.commands.cleanup_jobs._pre_delete_job_host_summaries') as mock_pre,
            mock.patch.object(cmd, '_delete_unpartitioned_events'),
        ):
            MockJob.objects.filter.return_value = mock_filter_qs
            MockJob.objects.select_related.return_value.filter.return_value.exclude.return_value = mock_qs
            skipped, deleted = cmd.cleanup_jobs()

        assert skipped == 10
        assert deleted == 0
        mock_pre.assert_not_called()
