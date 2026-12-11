import os
import runpy

import pytest


LOCAL_SETTINGS = (
    'ALLOWED_HOSTS',
    'BROADCAST_WEBSOCKET_PORT',
    'BROADCAST_WEBSOCKET_VERIFY_CERT',
    'BROADCAST_WEBSOCKET_PROTOCOL',
    'BROADCAST_WEBSOCKET_SECRET',
    'DATABASES',
    'CACHES',
    'DEBUG',
    'NAMED_URL_GRAPH',
)


def test_postprocess_auth_basic_enabled():
    """The final loaded settings should have basic auth enabled."""
    from awx.settings import REST_FRAMEWORK

    assert 'awx.api.authentication.LoggedBasicAuthentication' in REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES']


def test_default_settings():
    """Ensure that all default settings are present in the snapshot."""
    from django.conf import settings

    for k in dir(settings):
        if k not in settings.DEFAULTS_SNAPSHOT or k in LOCAL_SETTINGS:
            continue
        default_val = getattr(settings.default_settings, k, None)
        snapshot_val = settings.DEFAULTS_SNAPSHOT[k]
        assert default_val == snapshot_val, f'Setting for {k} does not match snapshot:\nsnapshot: {snapshot_val}\ndefault: {default_val}'


def test_django_conf_settings_is_awx_settings():
    """Ensure that the settings loaded from dynaconf are the same as the settings delivered to django."""
    from django.conf import settings
    from awx.settings import REST_FRAMEWORK

    assert settings.REST_FRAMEWORK == REST_FRAMEWORK


def test_dynaconf_is_awx_settings():
    """Ensure that the settings loaded from dynaconf are the same as the settings delivered to django."""
    from django.conf import settings
    from awx.settings import REST_FRAMEWORK

    assert settings.DYNACONF.REST_FRAMEWORK == REST_FRAMEWORK


def test_development_settings_can_be_directly_imported(monkeypatch):
    """Ensure that the development settings can be directly imported."""
    monkeypatch.setenv('AWX_MODE', 'development')
    from django.conf import settings
    from awx.settings.development import REST_FRAMEWORK
    from awx.settings.development import DEBUG  # actually set on defaults.py and not overridden in development.py

    assert settings.REST_FRAMEWORK == REST_FRAMEWORK
    assert DEBUG is True


def test_merge_application_name():
    """Ensure that the merge_application_name function works as expected."""
    from awx.settings.functions import merge_application_name

    settings = {
        "DATABASES__default__ENGINE": "django.db.backends.postgresql",
        "CLUSTER_HOST_ID": "test-cluster-host-id",
    }
    result = merge_application_name(settings)["DATABASES__default__OPTIONS__application_name"]
    assert result.startswith("awx-")
    assert "test-cluster" in result


@pytest.mark.parametrize(
    'dab_default,file_interval,env_interval,expected',
    [
        (None, None, None, 900),
        (30, None, None, 30),
        ('missing', None, None, 900),
        (None, 1800, None, 1800),
        (None, None, 3600, 3600),
        (None, 1800, 3600, 3600),
    ],
)
def test_resource_sync_interval(tmp_path, monkeypatch, dab_default, file_interval, env_interval, expected):
    """Resolve the schedule after DAB defaults, config files, and environment overrides load."""
    from ansible_base.lib.dynamic_config import dynaconf_helpers
    from awx import settings as awx_settings

    config_file = tmp_path / 'settings.py'
    config_file.write_text('' if file_interval is None else f'RESOURCE_SYNC_INTERVAL_SECONDS = {file_interval}\n')
    for key in list(os.environ):
        if key.startswith(('AWX_', 'DJANGO_')):
            monkeypatch.delenv(key)
    monkeypatch.setenv('DJANGO_SETTINGS_MODULE', 'awx.settings')
    monkeypatch.setenv('AWX_MODE', 'development')
    monkeypatch.setenv('AWX_SETTINGS_DIR', str(tmp_path / 'conf.d'))
    monkeypatch.setenv('AWX_SETTINGS_FILE', str(config_file))
    if env_interval is not None:
        monkeypatch.setenv('AWX_RESOURCE_SYNC_INTERVAL_SECONDS', str(env_interval))

    original_defaults = dynaconf_helpers.get_mergeable_dab_settings

    def get_dab_defaults(settings):
        defaults = original_defaults(settings)
        if dab_default == 'missing':
            defaults.pop('RESOURCE_SYNC_INTERVAL_SECONDS', None)
        elif dab_default is not None and 'RESOURCE_SYNC_INTERVAL_SECONDS' in defaults:
            defaults['RESOURCE_SYNC_INTERVAL_SECONDS'] = dab_default
        return defaults

    monkeypatch.setattr(dynaconf_helpers, 'get_mergeable_dab_settings', get_dab_defaults)
    # Execute the real initialization in a temporary module, preserving Django's loaded settings.
    loaded = runpy.run_path(awx_settings.__file__, run_name='awx.settings._resource_sync_test')
    schedule = loaded['DISPATCHER_SCHEDULE']
    snapshot = loaded['DEFAULTS_SNAPSHOT']
    sync_task = 'awx.main.tasks.system.periodic_resource_sync'
    interval = schedule[sync_task]['schedule']
    assert type(interval) is int
    assert loaded.get('RESOURCE_SYNC_INTERVAL_SECONDS') == (None if dab_default == 'missing' else expected)
    assert interval == expected
    assert snapshot.get('RESOURCE_SYNC_INTERVAL_SECONDS') == (None if dab_default == 'missing' else 900 if dab_default is None else dab_default)
    assert snapshot['DISPATCHER_SCHEDULE'][sync_task]['schedule'] == (900 if dab_default in (None, 'missing') else dab_default)
    assert schedule[sync_task]['task'] == sync_task
    assert schedule['awx.main.tasks.system.awx_periodic_scheduler']['schedule'] == 30


def test_resource_sync_interval_preserves_disabled_task():
    """Do not restore resource sync when it has been removed from the schedule."""
    from types import SimpleNamespace
    from awx.settings.functions import merge_resource_sync_interval

    assert merge_resource_sync_interval(SimpleNamespace(DISPATCHER_SCHEDULE={})) == {}
