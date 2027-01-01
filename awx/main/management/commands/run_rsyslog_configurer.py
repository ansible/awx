import logging
import json
import time

from django.core.management.base import BaseCommand
from django.conf import settings
from django.core.cache import cache
from django.db import connections

from ansible_base.lib.mssql.vendor import is_mssql

from awx.main.dispatch import pg_bus_conn
from awx.main.dispatch.worker.task import run_callable
from awx.main.utils.external_logging import reconfigure_rsyslog

logger = logging.getLogger('awx.main.rsyslog_configurer')


class Command(BaseCommand):
    """
    Rsyslog Configurer
    Runs as a management command and starts rsyslog configurer daemon. Daemon listens
    for pg_notify then calls reconfigure_rsyslog
    """

    help = 'Launch the rsyslog_configurer daemon'

    def handle(self, *arg, **options):
        if is_mssql(connections['default']):
            # SQL Server tech preview (AAP-106615): the pg_notify LISTEN
            # loop below is PostgreSQL-only. Apply the generated rsyslog
            # configuration once so external logging works from startup,
            # then idle — returning would make supervisord's autorestart
            # loop the process. Logging settings changes require a restart
            # to take effect; live reconfiguration on SQL Server is
            # tracked in AAP-106616.
            reconfigure_rsyslog()
            logger.warning(
                'rsyslog_configurer running in SQL Server tech preview mode: rsyslog '
                'configured from current settings; logging settings changes require a '
                'restart to apply (AAP-106616).'
            )
            while True:
                time.sleep(3600)
        try:
            with pg_bus_conn() as conn:
                conn.listen("rsyslog_configurer")
                # reconfigure rsyslog on start up
                reconfigure_rsyslog()
                for e in conn.events():
                    if e is not None:
                        logger.info("Change in logging settings found. Restarting rsyslogd")
                        # clear the cache of relevant settings then restart
                        setting_keys = [k for k in dir(settings) if k.startswith('LOG_AGGREGATOR')]
                        cache.delete_many(setting_keys)
                        settings._awx_conf_memoizedcache.clear()
                        body = json.loads(e.payload)
                        run_callable(body)
        except Exception:
            # Log unanticipated exception in addition to writing to stderr to get timestamps and other metadata
            logger.exception('Encountered unhandled error in rsyslog_configurer main loop')
            raise
