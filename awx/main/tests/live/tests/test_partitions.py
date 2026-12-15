from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from django.utils.timezone import now
from django.db import IntegrityError, connection, transaction

from awx.main.dispatch.worker.callback import _is_unique_constraint_violation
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


# The non-unique counter index each table carried before migration 0215 replaced it.
OLD_COUNTER_INDEXES = {
    'main_jobevent': 'main_jobeve_job_id_51c382_idx',
    'main_projectupdateevent': 'main_projec_project_69559a_idx',
    'main_inventoryupdateevent': 'main_invent_invento_364dcb_idx',
    'main_adhoccommandevent': 'main_adhocc_ad_hoc__a57777_idx',
    'main_systemjobevent': 'main_system_system__73537a_idx',
}


@pytest.mark.parametrize('event_class', EVENT_CLASSES)
def test_every_event_table_has_a_unique_counter_index_for_new_partitions(event_class):
    """Every partitioned event table has a unique counter index ON ONLY the parent, inherited by
    new partitions, and the old non-unique counter index is gone; partitions that already existed
    are left alone."""
    table = event_class._meta.db_table
    indexdef = _indexdef(f'{table}_counter_uniq')
    assert indexdef is not None, f'{table} has no unique counter index'
    assert indexdef.startswith(f'CREATE UNIQUE INDEX {table}_counter_uniq ON ONLY public.{table} ')
    assert indexdef.endswith(f'({event_class.JOB_REFERENCE}, job_created, counter)')
    assert _indexdef(OLD_COUNTER_INDEXES[table]) is None, f'{table} still has its old non-unique counter index'


def test_a_new_partition_rejects_a_duplicate_event():
    """A partition made by create_partition() gets the unique index on ATTACH, so a replayed event is refused."""
    start = datetime(2031, 1, 1, 5, tzinfo=timezone.utc)  # an hour nothing else creates a partition for
    fields = dict(job_id=1, job_created=start, created=start, modified=start, counter=7, event='runner_on_ok')
    with transaction.atomic():
        create_partition(JobEvent._meta.db_table, start=start)
        JobEvent.objects.create(uuid=str(uuid4()), **fields)
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            JobEvent.objects.create(uuid=str(uuid4()), **fields)
        assert _is_unique_constraint_violation(raised.value)  # the callback receiver drops it as already stored
        transaction.set_rollback(True)  # leave no partition or rows behind in the dev database


def test_backfill_converges_a_pre_migration_partition():
    """Reproduce the real pre-0215 state and converge it with the backfill.

    A pre-0215 partition is one that was attached before the parent's ``ON ONLY`` unique index
    existed, so it never got that index and can hold the duplicate ``(fk, job_created, counter)``
    rows the index is meant to prevent. That exact timeline is reproduced here on a dedicated
    partitioned table (the real ``main_*event`` parents share one unique index, which cannot be
    dropped per-partition, so manipulating them would disturb other partitions). The backfill then
    purges the duplicates, builds the unique index ``CONCURRENTLY``, and attaches it to the parent
    so the partition refuses a replayed event -- the same code path the command runs in production.
    """
    from awx.main.management.commands.backfill_event_counter_uniq import backfill_partition, _partition_has_uniq

    parent = 'backfill_test_event'
    partition = f'{parent}_20310201_05'
    parent_uniq = f'{parent}_counter_uniq'
    ts = '2031-02-01 05:30+00'
    try:
        with connection.cursor() as cursor:
            cursor.execute(f'DROP TABLE IF EXISTS {parent} CASCADE')
            cursor.execute(
                f'CREATE TABLE {parent} (job_id integer NOT NULL, job_created timestamptz NOT NULL, counter integer NOT NULL) PARTITION BY RANGE (job_created)'
            )
            # Attach the partition BEFORE any unique index exists -- the pre-0215 timeline.
            cursor.execute(f'CREATE TABLE {partition} (LIKE {parent} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)')
            cursor.execute(f"ALTER TABLE {parent} ATTACH PARTITION {partition} FOR VALUES FROM ('2031-02-01 05:00+00') TO ('2031-02-01 06:00+00')")
            # Duplicate + distinct rows, accepted because there is no unique index yet.
            cursor.execute(f"INSERT INTO {partition} (job_id, job_created, counter) VALUES (1, '{ts}', 7), (1, '{ts}', 7), (1, '{ts}', 8)")
            # Parent gets the ON ONLY unique index; the existing partition is skipped, as in 0215.
            cursor.execute(f'CREATE UNIQUE INDEX {parent_uniq} ON ONLY {parent} (job_id, job_created, counter)')
            assert not _partition_has_uniq(cursor, parent_uniq, partition)

            # Backfill: purge duplicates, build CONCURRENTLY, attach to the parent.
            removed = backfill_partition(cursor, parent, 'job_id', partition)
            assert removed == 1  # exactly the one duplicate row
            assert _partition_has_uniq(cursor, parent_uniq, partition)

            cursor.execute(f'SELECT count(*) FROM {partition}')
            assert cursor.fetchone()[0] == 2  # one row per counter survives

        # The partition now rejects a replayed event through the attached unique index.
        with pytest.raises(IntegrityError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f"INSERT INTO {partition} (job_id, job_created, counter) VALUES (1, '{ts}', 7)")
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f'DROP TABLE IF EXISTS {parent} CASCADE')
