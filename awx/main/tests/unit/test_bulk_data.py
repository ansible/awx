import logging
import runpy
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from unittest.mock import MagicMock, Mock

import django
import pytest
from django.db import transaction
from django.utils import timezone as django_timezone

from awx.main import models, signals
from awx.main.utils import common


GENERATOR = Path(__file__).resolve().parents[4] / 'tools/data_generators/rbac_dummy_data_generator.py'
JOB_CREATED = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


@pytest.fixture
def generate_events(monkeypatch):
    def run(vendor, jobs_created, event_count):
        jobs = [models.Job(id=i, pk=i, created=JOB_CREATED) for i in range(1, len(jobs_created) + 1)]
        monkeypatch.setattr(models.Job, 'credentials', MagicMock())
        monkeypatch.setattr(models.Job.objects, 'get_or_create', Mock(side_effect=list(zip(jobs, jobs_created))))
        monkeypatch.setattr(models.User.objects, 'get_or_create', Mock(return_value=(Mock(), False)))
        for model in (models.Organization, models.Credential, models.Project, models.JobTemplate):
            instance = MagicMock()
            instance.name = model.__name__
            instance.organization.inventories.count.return_value = 0
            instance.inventory = None
            instance.pk = 1
            monkeypatch.setattr(model.objects, 'get_or_create', Mock(return_value=(instance, True)))
        monkeypatch.setattr(models.CredentialType.objects, 'filter', MagicMock())
        monkeypatch.setattr(signals, 'disable_activity_stream', nullcontext)
        monkeypatch.setattr(signals, 'disable_computed_fields', nullcontext)
        monkeypatch.setattr(models, 'batch_role_ancestor_rebuilding', nullcontext)
        monkeypatch.setattr(transaction, 'atomic', nullcontext)
        monkeypatch.setattr(django, 'setup', lambda: None)

        # The script overrides these attributes in its own process.
        monkeypatch.setattr(models.PrimordialModel, 'save', models.PrimordialModel.save)
        monkeypatch.setattr(models.Project, 'update', models.Project.update)
        logger = logging.getLogger('awx.main')
        monkeypatch.setattr(logger, 'propagate', logger.propagate)

        connection = MagicMock(vendor=vendor)
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = []
        monkeypatch.setattr(common, 'connection', connection)
        operations = Mock()
        cursor.execute = operations.execute
        monkeypatch.setattr(models.JobEvent.objects, 'bulk_create', operations.bulk_create)

        counts = {
            'organizations': 1,
            'users': 1,
            'teams': 0,
            'projects': 1,
            'job-templates': 1,
            'schedules': 0,
            'credentials': 1,
            'inventories': 0,
            'inventory-groups': 0,
            'inventory-hosts': 0,
            'wfjts': 0,
            'nodes': 0,
            'labels': 0,
            'jobs': len(jobs),
            'job-events': event_count,
        }
        monkeypatch.setattr(sys, 'argv', [str(GENERATOR), *(f'--{key}={value}' for key, value in counts.items())])
        runpy.run_path(str(GENERATOR), run_name='__main__')

        batches = [call.args[0] for call in operations.bulk_create.call_args_list]
        return batches, operations, connection

    return run


@pytest.mark.parametrize('vendor', ['postgresql', 'microsoft'])
def test_bulk_data_generates_job_events_in_exact_batches(generate_events, vendor, monkeypatch):
    ticks = count()
    monkeypatch.setattr(django_timezone, 'now', lambda: JOB_CREATED + timedelta(days=1, microseconds=next(ticks)))

    batches, operations, connection = generate_events(vendor, [True], 103)
    events = [event for batch in batches for event in batch]
    assert all(event.job_created == JOB_CREATED for event in events)
    assert [len(batch) for batch in batches] == [100, 3]
    assert [event.counter for event in events] == list(range(1, 104))
    assert all(event.job_id == 1 and event.event == 'runner_on_ok' for event in events)
    assert all(event.created and event.created != event.job_created for event in events)
    assert len({event.created for event in events}) == len(events)
    assert all(event.uuid for event in events)
    assert len({event.uuid for event in events}) == 103
    for batch in batches:
        assert {event.modified for event in batch} == {batch[0].modified}
        assert all(event.modified is not None and event.created < event.modified for event in batch)
    assert batches[0][0].modified < batches[1][0].modified

    if vendor == 'postgresql':
        assert [call[0] for call in operations.mock_calls] == ['execute', 'execute', 'bulk_create', 'bulk_create']
        ddl = operations.execute.call_args.args[0]
        assert 'ATTACH PARTITION main_jobevent_20240102_03' in ddl
        assert '2024-01-02 03:00:00+00:00' in ddl
    else:
        connection.cursor.assert_not_called()


def test_bulk_data_skips_existing_jobs_and_keeps_the_next_job_allocation(generate_events):
    batches, _, connection = generate_events('microsoft', [False, True, True], 2)

    assert [[event.job_id for event in batch] for batch in batches] == [[2]]
    connection.cursor.assert_not_called()
