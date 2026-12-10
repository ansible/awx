"""Unique (job, job_created, counter) index on the partitioned JobEvent table.

Adoption can stream one receptor work unit twice, so the callback receiver relies on this index to
refuse an event that is already stored. It is created ON ONLY the parent table: that is instant,
because no existing partition gets built, and every partition attached afterwards gets the index.
Partitions that already exist are left without it until cleanup drops them, and Postgres keeps
reporting the parent index as invalid for that reason. job_created is the partition key, so a
duplicate can never span partitions and the per-partition indexes are enough to keep it out.
"""

from django.db import migrations, models

from ._vendor_aware import dbawaremigrations


class Migration(migrations.Migration):
    dependencies = [
        ('main', '0214_instance_departed_at'),
    ]

    operations = [
        # Keep database creation separate from Django's constraint state: ON ONLY is required
        # to avoid building unique indexes on existing partitions, which may contain duplicates.
        # New partitions inherit the index automatically. Do not replace this SQL with a normal
        # AddConstraint database operation, which would also index existing partitions.
        # The state constraint deliberately uses positional F() expressions, not fields=:
        # Django must manage this standalone index with CREATE UNIQUE INDEX / DROP INDEX,
        # rather than ALTER TABLE ADD/DROP CONSTRAINT. SQLite intentionally executes no SQL.
        #
        # Django 5.2.17 autodetects these model changes as RemoveIndex, then AddConstraint.
        # Its PostgreSQL SQL (wrapped here for readability) is:
        #   DROP INDEX IF EXISTS "main_jobeve_job_id_51c382_idx";
        #   CREATE UNIQUE INDEX "main_jobevent_counter_uniq"
        #       ON "main_jobevent" ("job_id", "job_created", "counter");
        # We create first, then drop the old index, within this atomic migration. The CREATE
        # below differs from Django's SQL only by ONLY. Do not add IF NOT EXISTS: Django
        # would fail if the name already existed, and silently accepting it would not verify
        # that the existing index has the intended definition.
        #
        # Django's reverse SQL drops the unique index and recreates the non-unique index:
        #   DROP INDEX IF EXISTS "main_jobevent_counter_uniq";
        #   CREATE INDEX "main_jobeve_job_id_51c382_idx"
        #       ON "main_jobevent" ("job_id", "job_created", "counter");
        # Our reverse uses those same statements in the opposite order: RemoveIndex reverses
        # first, rebuilding the old index on existing partitions, then RunSQL drops the unique
        # index. Keep IF EXISTS on the DROP: that matches Django's PostgreSQL SQL.
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql='CREATE UNIQUE INDEX "main_jobevent_counter_uniq" ON ONLY "main_jobevent" ("job_id", "job_created", "counter")',
                    reverse_sql='DROP INDEX IF EXISTS "main_jobevent_counter_uniq"',
                    sqlite_sql=dbawaremigrations.RunSQL.noop,
                    sqlite_reverse_sql=dbawaremigrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name='jobevent',
                    constraint=models.UniqueConstraint(models.F('job'), models.F('job_created'), models.F('counter'), name='main_jobevent_counter_uniq'),
                ),
            ],
        ),
        # Replace the old non-unique index, including its indexes on existing partitions.
        # Those existing partitions will have no counter index until cleanup drops them.
        # On PostgreSQL this is Django's standard DROP INDEX; the db-aware variant only
        # differs on SQLite (tests), where earlier table rewrites already dropped this
        # index, so there is nothing to drop.
        dbawaremigrations.RemoveIndex(
            model_name='jobevent',
            name='main_jobeve_job_id_51c382_idx',
        ),
    ]
