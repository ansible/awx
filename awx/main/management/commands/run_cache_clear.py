import logging
import json
import time

from django.core.management.base import BaseCommand
from django.db import connections

from ansible_base.lib.mssql.vendor import is_mssql

from awx.main.dispatch import pg_bus_conn
from awx.main.dispatch.worker.task import run_callable

logger = logging.getLogger('awx.main.cache_clear')


class Command(BaseCommand):
    """
    Cache Clear
    Runs as a management command and starts a daemon that listens for a pg_notify message to clear the cache.
    """

    help = 'Launch the cache clear daemon'

    def handle(self, *arg, **options):
        if is_mssql(connections['default']):
            # SQL Server tech preview (AAP-106615): this daemon is a legacy
            # raw-LISTEN consumer of the tower_settings_change channel. On
            # SQL Server that channel is consumed by the dispatcherd
            # service through the Service Broker broker, which delivers the
            # clear_setting_cache task to every node — this daemon would only
            # double-process it. Idle rather than LISTEN (returning would
            # make supervisord's autorestart loop the process).
            logger.info('cache_clear: settings-change propagation is handled by the dispatcherd service on this backend; idling (AAP-106615).')
            while True:
                time.sleep(3600)
        try:
            with pg_bus_conn() as conn:
                conn.listen("tower_settings_change")
                for e in conn.events():
                    if e is not None:
                        body = json.loads(e.payload)
                        logger.info(f"Cache clear request received. Clearing now, payload: {e.payload}")
                        run_callable(body)

        except Exception:
            # Log unanticipated exception in addition to writing to stderr to get timestamps and other metadata
            logger.exception('Encountered unhandled error in cache clear main loop')
            raise
