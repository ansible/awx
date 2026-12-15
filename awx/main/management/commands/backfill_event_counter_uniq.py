"""Backfill the unique counter index onto event partitions that predate migration 0215.

Migration 0215 creates ``<table>_counter_uniq`` ``ON ONLY`` each partitioned event parent, so
only partitions attached afterwards inherit it; partitions that already existed are left without
any counter index (0215's ``RemoveIndex`` drops the old non-unique one from them too). This command
converges those pre-migration partitions to the same state as new ones, on a live system:

For every partition that is not already covered by the parent's unique index, it

  1. purges duplicate ``(<fk>, job_created, counter)`` rows -- an existing partition can hold the
     adoption-replay duplicates the unique index is meant to prevent, and a unique index cannot be
     built over them. One arbitrary row per group is kept;
  2. builds ``<partition>_counter_uniq`` with ``CREATE UNIQUE INDEX CONCURRENTLY`` -- no table lock,
     so running jobs keep inserting; and
  3. ``ALTER INDEX ... ATTACH PARTITION`` attaches it to the parent's partitioned unique index.

Once every partition is attached, the parent index flips to valid and the table has one coherent
uniqueness guarantee. Postgres-only; event partitioning does not exist on SQLite or SQL Server.

Run manually (``awx-manage backfill_event_counter_uniq``) or from a background task. It is
idempotent -- already-covered partitions are skipped -- so it is safe to rerun or schedule.
"""

import logging

from django.core.management.base import BaseCommand
from django.db import connection

from awx.main.models import JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, SystemJobEvent

logger = logging.getLogger('awx.main.commands.backfill_event_counter_uniq')

# The five partitioned event models. table = db_table, fk column = JOB_REFERENCE.
EVENT_MODELS = (JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, SystemJobEvent)


def _partitions_for(cursor, table):
    """Child partition table names of a partitioned parent, oldest name first."""
    cursor.execute(
        "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = %s::regclass ORDER BY 1",
        [table],
    )
    return [row[0] for row in cursor.fetchall()]


def _partition_has_uniq(cursor, parent_uniq, partition):
    """True if `partition` already carries a child index attached to the parent unique index."""
    cursor.execute(
        "SELECT 1 FROM pg_inherits i JOIN pg_index idx ON idx.indexrelid = i.inhrelid WHERE i.inhparent = %s::regclass AND idx.indrelid = %s::regclass LIMIT 1",
        [parent_uniq, partition],
    )
    return cursor.fetchone() is not None


def _duplicate_event_count(cursor, partition, fk_column):
    """How many rows a purge would delete (total minus distinct counter tuples)."""
    cursor.execute(f'SELECT count(*) - count(DISTINCT ("{fk_column}", job_created, counter)) FROM "{partition}"')
    return cursor.fetchone()[0]


def _purge_duplicates(cursor, partition, fk_column):
    """Delete duplicate (<fk>, job_created, counter) rows, keeping one (lowest ctid) per group."""
    cursor.execute(
        f'DELETE FROM "{partition}" a USING "{partition}" b '
        f'WHERE a.ctid < b.ctid '
        f'AND a."{fk_column}" = b."{fk_column}" '
        f'AND a.job_created = b.job_created '
        f'AND a.counter = b.counter'
    )
    return cursor.rowcount


def backfill_partition(cursor, table, fk_column, partition):
    """Purge duplicates, build the unique index CONCURRENTLY, and attach it to the parent.

    Must run with the connection in autocommit (no open transaction): CREATE INDEX CONCURRENTLY
    cannot run inside a transaction block. Returns the number of duplicate rows purged.
    """
    parent_uniq = f'{table}_counter_uniq'
    child_uniq = f'{partition}_counter_uniq'
    removed = _purge_duplicates(cursor, partition, fk_column)
    cursor.execute(f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "{child_uniq}" ON "{partition}" ("{fk_column}", job_created, counter)')
    cursor.execute(f'ALTER INDEX "{parent_uniq}" ATTACH PARTITION "{child_uniq}"')
    return removed


def backfill_counter_uniq_indexes(dry_run=False, log=logger.info):
    """Backfill every pre-0215 partition across all five event tables. Idempotent."""
    with connection.cursor() as cursor:
        for model in EVENT_MODELS:
            table = model._meta.db_table
            fk_column = model.JOB_REFERENCE
            parent_uniq = f'{table}_counter_uniq'
            for partition in _partitions_for(cursor, table):
                if _partition_has_uniq(cursor, parent_uniq, partition):
                    continue
                if dry_run:
                    dupes = _duplicate_event_count(cursor, partition, fk_column)
                    log(f'[dry-run] {partition}: would purge {dupes} duplicate event(s) and build {partition}_counter_uniq')
                    continue
                removed = backfill_partition(cursor, table, fk_column, partition)
                log(f'{partition}: purged {removed} duplicate event(s), built and attached {partition}_counter_uniq')


class Command(BaseCommand):
    help = 'Backfill the unique counter index onto event partitions that predate migration 0215, purging duplicate events first.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report what would be purged and built without changing anything.',
        )

    def handle(self, *args, **options):
        if connection.vendor != 'postgresql':
            self.stderr.write(f'Event partitioning is PostgreSQL-only; nothing to do on {connection.vendor}.')
            return
        backfill_counter_uniq_indexes(dry_run=options['dry_run'], log=self.stdout.write)
