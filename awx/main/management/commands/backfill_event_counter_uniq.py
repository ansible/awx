"""Backfill the unique counter index onto event partitions that predate migration 0215.

Migration 0215 creates ``<table>_counter_uniq`` ``ON ONLY`` each partitioned event parent, so
only partitions attached afterwards inherit it; partitions that already existed are left without
any counter index (0215's ``RemoveIndex`` drops the old non-unique one from them too). This command
converges those pre-migration partitions to the same state as new ones, on a live system.

For every partition that is not already covered by the parent's unique index, it

  1. drops any leftover INVALID ``<partition>_counter_uniq`` from a previously interrupted run
     (an interrupted ``CONCURRENTLY`` build leaves an invalid index that ``CREATE ... IF NOT EXISTS``
     would refuse to rebuild), so the backfill self-heals on the next pass;
  2. purges duplicate ``(<fk>, job_created, counter)`` rows -- an existing partition can hold the
     adoption-replay duplicates the unique index is meant to prevent, and a unique index cannot be
     built over them. One arbitrary row per group is kept;
  3. builds ``<partition>_counter_uniq`` with ``CREATE UNIQUE INDEX CONCURRENTLY`` -- no table lock,
     so running jobs keep inserting; and
  4. ``ALTER INDEX ... ATTACH PARTITION`` attaches it to the parent's partitioned unique index.

Once every partition is attached, the parent index flips to valid and the table has one coherent
uniqueness guarantee. Postgres-only; event partitioning does not exist on SQLite or SQL Server.

Scale and urgency
-----------------
This is low-urgency, potentially long-running convergence. New partitions already carry the index,
so newly inserted events are already protected from duplicates; this command only converges the old
partitions and flips the parent index to ``valid`` once ALL of them are attached. It can therefore
crawl in the background. A busy system can have tens of thousands of hourly partitions, and each one
is a ``CONCURRENTLY`` build, so a single full pass may take hours.

Each partition is processed OUTSIDE any transaction, in autocommit: ``CREATE INDEX CONCURRENTLY``
cannot run inside a transaction block, and wrapping a partition in a transaction would break it.
That also means the work is not atomic across partitions -- but it does not need to be, because the
whole operation is idempotent (already-attached partitions are skipped) and self-healing (invalid
leftovers are dropped and rebuilt), so an interrupted run simply resumes where it left off.

Recommended operation
---------------------
Run it repeatedly (or as a periodic/background task) until the reported ``remaining`` count is 0::

    awx-manage backfill_event_counter_uniq --dry-run                 # size the job first, no changes
    awx-manage backfill_event_counter_uniq --limit 500              # bound each run so it can be scheduled
    awx-manage backfill_event_counter_uniq --max-seconds 1800       # or bound by wall-clock time
    awx-manage backfill_event_counter_uniq --max-age-days 90        # cover only history retention keeps

Partitions are processed newest-first, so the most relevant history is covered soonest. Use
``--max-age-days`` to skip partitions old enough that ``cleanup_jobs`` will drop them before they
matter -- there is no point building an index on a partition that is about to be deleted.
"""

import logging
import re
import time
from datetime import datetime, timedelta, timezone

from django.core.management.base import BaseCommand
from django.db import connection

from awx.main.models import JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, SystemJobEvent

logger = logging.getLogger('awx.main.commands.backfill_event_counter_uniq')

# The five partitioned event models. table = db_table, fk column = JOB_REFERENCE.
EVENT_MODELS = (JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, SystemJobEvent)

# Partition names are ``{table}_{YYYYMMDD}_{HH}`` (see awx.main.utils.common.create_partition).
_PARTITION_SUFFIX_RE = re.compile(r'_(\d{8})_(\d{2})$')


def _partition_timestamp(partition):
    """Parse the UTC start time from a partition name's ``_YYYYMMDD_HH`` suffix.

    Returns ``None`` if the name does not carry a parseable suffix, so callers can decide how to
    handle it (we process such partitions rather than silently skip them on an age filter).
    """
    match = _PARTITION_SUFFIX_RE.search(partition)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1) + match.group(2), '%Y%m%d%H').replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _partitions_for(cursor, table):
    """Child partition table names of a partitioned parent, NEWEST name first.

    Names sort chronologically (``{table}_{YYYYMMDD}_{HH}``), so ``ORDER BY 1 DESC`` is newest-first.
    """
    cursor.execute(
        "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = %s::regclass ORDER BY 1 DESC",
        [table],
    )
    return [row[0] for row in cursor.fetchall()]


def _partition_counts(cursor, table):
    """(total partitions, how many still need the counter index) for a parent, via set-based counts.

    A partition is covered exactly when a child index of it is attached to the parent's partitioned
    unique index, i.e. there is a ``pg_inherits`` row whose parent is ``<table>_counter_uniq``.
    """
    parent_uniq = f'{table}_counter_uniq'
    cursor.execute("SELECT count(*) FROM pg_inherits WHERE inhparent = %s::regclass", [table])
    total = cursor.fetchone()[0]
    cursor.execute("SELECT count(*) FROM pg_inherits WHERE inhparent = %s::regclass", [parent_uniq])
    attached = cursor.fetchone()[0]
    return total, total - attached


def _partition_has_uniq(cursor, parent_uniq, partition):
    """True if `partition` already carries a child index attached to the parent unique index."""
    cursor.execute(
        "SELECT 1 FROM pg_inherits i JOIN pg_index idx ON idx.indexrelid = i.inhrelid WHERE i.inhparent = %s::regclass AND idx.indrelid = %s::regclass LIMIT 1",
        [parent_uniq, partition],
    )
    return cursor.fetchone() is not None


def _index_is_invalid(cursor, index_name):
    """True if an index of this name exists but is marked invalid (``pg_index.indisvalid = false``).

    An interrupted ``CREATE UNIQUE INDEX CONCURRENTLY`` leaves exactly such an index behind.
    """
    cursor.execute(
        "SELECT 1 FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = %s AND c.relkind IN ('i', 'I') AND NOT i.indisvalid LIMIT 1",
        [index_name],
    )
    return cursor.fetchone() is not None


def _drop_invalid_index(cursor, index_name):
    """Drop `index_name` if (and only if) it exists and is invalid. Returns True if it was dropped.

    Safe and idempotent: a valid index is left untouched, and a missing index is a no-op. This lets a
    run that was interrupted mid-``CONCURRENTLY`` self-heal on the next pass -- otherwise the leftover
    invalid index makes ``CREATE ... IF NOT EXISTS`` a no-op and a subsequent ATTACH would never make
    the parent index valid.
    """
    if not _index_is_invalid(cursor, index_name):
        return False
    cursor.execute(f'DROP INDEX IF EXISTS "{index_name}"')
    return True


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
    """Self-heal, purge duplicates, build the unique index CONCURRENTLY, and attach it to the parent.

    Must run with the connection in autocommit (no open transaction): CREATE INDEX CONCURRENTLY
    cannot run inside a transaction block. Returns ``(duplicate_rows_purged, dropped_invalid_leftover)``.
    """
    parent_uniq = f'{table}_counter_uniq'
    child_uniq = f'{partition}_counter_uniq'
    healed = _drop_invalid_index(cursor, child_uniq)
    removed = _purge_duplicates(cursor, partition, fk_column)
    cursor.execute(f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "{child_uniq}" ON "{partition}" ("{fk_column}", job_created, counter)')
    cursor.execute(f'ALTER INDEX "{parent_uniq}" ATTACH PARTITION "{child_uniq}"')
    return removed, healed


def backfill_counter_uniq_indexes(dry_run=False, limit=None, max_seconds=None, max_age_days=None, models=EVENT_MODELS, log=logger.info):
    """Backfill pre-0215 partitions across all five event tables, newest-first. Idempotent.

    ``limit`` caps how many partitions are processed this run (across all tables); ``max_seconds``
    stops launching new partitions once that much wall-clock time has elapsed; ``max_age_days`` skips
    partitions whose timestamp is older than that. All three default to unlimited. The function logs a
    start summary, per-partition progress, and an end summary (processed, purged, remaining).

    ``models`` defaults to the five real event models; tests override it to run against throwaway
    partitioned tables. Each item only needs ``_meta.db_table`` and ``JOB_REFERENCE``.
    """
    started_at = time.monotonic()
    age_cutoff = None
    if max_age_days is not None:
        age_cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    processed = 0
    purged = 0
    healed_count = 0
    skipped_old = 0
    stop_reason = None  # 'limit' or 'max-seconds' once a budget is exhausted

    with connection.cursor() as cursor:
        # Start summary: how much work is there, across every event table?
        total_partitions = 0
        total_needing = 0
        for model in models:
            table = model._meta.db_table
            n_total, n_need = _partition_counts(cursor, table)
            total_partitions += n_total
            total_needing += n_need
            log(f'{table}: {n_need} of {n_total} partition(s) need the counter index')
        log(f'total: {total_needing} of {total_partitions} partition(s) across all event tables need the counter index')
        if age_cutoff is not None:
            log(f'skipping partitions older than {max_age_days} day(s) (started before {age_cutoff:%Y-%m-%d %H:%M} UTC)')
        if dry_run:
            log('[dry-run] no changes will be made')

        progress_total = total_needing  # the N in the (k/N) per-partition progress

        for model in models:
            if stop_reason is not None:
                break
            table = model._meta.db_table
            fk_column = model.JOB_REFERENCE
            parent_uniq = f'{table}_counter_uniq'
            for partition in _partitions_for(cursor, table):
                if _partition_has_uniq(cursor, parent_uniq, partition):
                    continue

                # Partition needs backfill. Apply the age filter before spending any budget on it.
                if age_cutoff is not None:
                    ts = _partition_timestamp(partition)
                    if ts is None:
                        log(f'{partition}: could not parse a timestamp from the name; processing it rather than risk skipping needed history')
                    elif ts < age_cutoff:
                        skipped_old += 1
                        continue

                # Budget checks: finish the current partition set, but launch no new ones.
                if limit is not None and processed >= limit:
                    stop_reason = 'limit'
                    break
                if max_seconds is not None and (time.monotonic() - started_at) >= max_seconds:
                    stop_reason = 'max-seconds'
                    break

                processed += 1
                if dry_run:
                    dupes = _duplicate_event_count(cursor, partition, fk_column)
                    log(f'[dry-run] ({processed}/{progress_total}) {partition}: would purge {dupes} duplicate event(s) and build {partition}_counter_uniq')
                    continue

                removed, healed = backfill_partition(cursor, table, fk_column, partition)
                purged += removed
                if healed:
                    healed_count += 1
                heal_note = ' (dropped an INVALID leftover index first)' if healed else ''
                log(f'({processed}/{progress_total}) {partition}: purged {removed} duplicate event(s), built and attached {partition}_counter_uniq{heal_note}')

        # End summary: recompute remaining with cheap set-based counts so it is exact regardless of
        # where the run stopped or what the age filter skipped.
        remaining = sum(_partition_counts(cursor, model._meta.db_table)[1] for model in models)

    verb = 'would process' if dry_run else 'processed'
    summary = f'{verb} {processed} partition(s) this run'
    if not dry_run:
        summary += f', purged {purged} duplicate event(s)'
        if healed_count:
            summary += f', self-healed {healed_count} INVALID leftover index(es)'
    if skipped_old:
        summary += f', skipped {skipped_old} partition(s) older than --max-age-days'
    summary += f'; {remaining} partition(s) still need the counter index'
    if stop_reason == 'limit':
        summary += ' (stopped at --limit; rerun to continue)'
    elif stop_reason == 'max-seconds':
        summary += ' (stopped at --max-seconds; rerun to continue)'
    elif remaining == 0:
        summary += ' -- done, every partition is converged'
    else:
        summary += ' (rerun to continue)'
    log(summary)
    return {'processed': processed, 'purged': purged, 'healed': healed_count, 'skipped_old': skipped_old, 'remaining': remaining}


class Command(BaseCommand):
    help = (
        'Backfill the unique counter index onto event partitions that predate migration 0215. '
        'Self-healing, idempotent, and bounded by --limit/--max-seconds: run it repeatedly (or as a '
        'periodic task) until it reports 0 partitions remaining. PostgreSQL only.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report how many partitions still need the index, and what each would purge/build, without making any changes. Use this to size the job first.',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=None,
            metavar='N',
            help='Process at most N partitions this run (counted across all five event tables), then stop. Default: no limit. Use to bound a scheduled/repeated run.',
        )
        parser.add_argument(
            '--max-seconds',
            type=int,
            default=None,
            metavar='S',
            help='After S seconds of wall-clock time, finish the current partition and launch no more. Default: no time limit. Use to bound a scheduled/repeated run.',
        )
        parser.add_argument(
            '--max-age-days',
            type=int,
            default=None,
            metavar='D',
            help='Skip partitions whose hour is older than D days, so retention (cleanup_jobs) can drop them instead. Default: process all ages.',
        )

    def handle(self, *args, **options):
        if connection.vendor != 'postgresql':
            self.stderr.write(f'Event partitioning is PostgreSQL-only; nothing to do on {connection.vendor}.')
            return
        for name in ('limit', 'max_seconds', 'max_age_days'):
            if options[name] is not None and options[name] < 0:
                self.stderr.write(f'--{name.replace("_", "-")} must be a non-negative integer.')
                return
        backfill_counter_uniq_indexes(
            dry_run=options['dry_run'],
            limit=options['limit'],
            max_seconds=options['max_seconds'],
            max_age_days=options['max_age_days'],
            log=self.stdout.write,
        )
