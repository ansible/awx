from unittest import mock

import pytest

from awx.main.management.commands import run_rsyslog_configurer


class Idled(Exception):
    """Sentinel proving the command reached its idle loop."""


def test_mssql_applies_startup_config_and_idles_without_listen():
    """On SQL Server the pg_notify LISTEN loop cannot run. The configurer
    must still apply the generated rsyslog configuration once — external
    logging works from startup — and then idle rather than exit, so
    supervisord's autorestart does not loop the process (AAP-106615)."""
    cmd = run_rsyslog_configurer.Command()
    with (
        mock.patch('awx.main.management.commands.run_rsyslog_configurer.is_mssql', return_value=True),
        mock.patch('awx.main.management.commands.run_rsyslog_configurer.reconfigure_rsyslog') as reconf,
        mock.patch('awx.main.management.commands.run_rsyslog_configurer.pg_bus_conn') as bus,
        mock.patch('awx.main.management.commands.run_rsyslog_configurer.time.sleep', side_effect=[None, Idled()]),
    ):
        with pytest.raises(Idled):
            cmd.handle()
    reconf.assert_called_once_with()
    bus.assert_not_called()


def test_postgres_keeps_the_listen_loop():
    """The PostgreSQL path is unchanged: listen, initial reconfigure, and
    the event loop run exactly as before the vendor branch."""
    cmd = run_rsyslog_configurer.Command()
    conn = mock.MagicMock()
    conn.events.return_value = iter([None])
    with (
        mock.patch('awx.main.management.commands.run_rsyslog_configurer.is_mssql', return_value=False),
        mock.patch('awx.main.management.commands.run_rsyslog_configurer.reconfigure_rsyslog') as reconf,
        mock.patch('awx.main.management.commands.run_rsyslog_configurer.pg_bus_conn') as bus,
    ):
        bus.return_value.__enter__.return_value = conn
        cmd.handle()
    conn.listen.assert_called_once_with('rsyslog_configurer')
    reconf.assert_called_once_with()


def test_cache_clear_idles_on_mssql_without_listen():
    """run_cache_clear is a legacy raw-LISTEN consumer of
    tower_settings_change; on SQL Server the dispatcherd service consumes
    that channel through the Service Broker, so the daemon idles instead
    (AAP-106615)."""
    from awx.main.management.commands import run_cache_clear

    cmd = run_cache_clear.Command()
    with (
        mock.patch('awx.main.management.commands.run_cache_clear.is_mssql', return_value=True),
        mock.patch('awx.main.management.commands.run_cache_clear.pg_bus_conn') as bus,
        mock.patch('awx.main.management.commands.run_cache_clear.time.sleep', side_effect=[None, Idled()]),
    ):
        with pytest.raises(Idled):
            cmd.handle()
    bus.assert_not_called()


def test_cache_clear_keeps_the_listen_loop_on_postgres():
    from awx.main.management.commands import run_cache_clear

    cmd = run_cache_clear.Command()
    conn = mock.MagicMock()
    conn.events.return_value = iter([None])
    with (
        mock.patch('awx.main.management.commands.run_cache_clear.is_mssql', return_value=False),
        mock.patch('awx.main.management.commands.run_cache_clear.pg_bus_conn') as bus,
    ):
        bus.return_value.__enter__.return_value = conn
        cmd.handle()
    conn.listen.assert_called_once_with('tower_settings_change')
