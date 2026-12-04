"""Provision dispatcherd's Service Broker objects after forward migrations.

The receiver keeps the failure contract of a migration: a provisioning
failure fails ``migrate`` (the Operator's ``run-migrations`` init container,
the installer's migrate one-shot), because working dispatch is as much a
part of a Microsoft SQL Server deployment as the schema itself. On other
backends ``provision_service_broker`` is a no-op.
"""

import logging

from awx.main.management.commands.setup_service_broker import provision_service_broker

logger = logging.getLogger('awx.main.signals_service_broker')


def setup_service_broker(**kwargs) -> None:
    """Set up the Service Broker on the default database.

    Does nothing unless the invocation follows forward migrations of the
    default alias: a migration plan must be present, contain no rollbacks,
    and name the default database. Provisioning failures propagate.
    """
    if 'plan' not in kwargs:
        # Called without a plan (e.g. flush) — nothing to provision after.
        return

    for _migration, rolled_back in kwargs['plan']:
        if rolled_back:
            # Rolling back migrations — do not provision.
            return

    if kwargs.get('using', 'default') != 'default':
        return

    provision_service_broker(using='default')
