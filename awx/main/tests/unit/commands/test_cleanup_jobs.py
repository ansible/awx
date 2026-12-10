from unittest import mock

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
