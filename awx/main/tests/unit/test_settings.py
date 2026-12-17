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


def test_merge_application_name_mssql_maps_to_odbc_app():
    """On the microsoft vendor the application name rides the ODBC connection
    string (APP= via extra_params), never a bare psycopg kwarg that
    mssql-django would pass through to the connect call and fail on."""
    from awx.settings.functions import merge_application_name

    settings = {
        "DATABASES__default__ENGINE": "ansible_base.backends.mssql",
        "CLUSTER_HOST_ID": "test-cluster-host-id",
    }
    result = merge_application_name(settings)
    assert "DATABASES__default__OPTIONS__application_name" not in result
    extra = result["DATABASES__default__OPTIONS__extra_params"]
    assert "APP=awx-" in extra
    assert "test-cluster" in extra


def test_merge_application_name_mssql_appends_to_existing_extra_params():
    """The dev template ships Encrypt/TrustServerCertificate in extra_params;
    the APP keyword must append to them, not replace them (CodeRabbit)."""
    from awx.settings.functions import merge_application_name

    settings = {
        "DATABASES__default__ENGINE": "ansible_base.backends.mssql",
        "DATABASES__default__OPTIONS__extra_params": "Encrypt=yes;TrustServerCertificate=yes",
        "CLUSTER_HOST_ID": "test-cluster-host-id",
    }
    extra = merge_application_name(settings)["DATABASES__default__OPTIONS__extra_params"]
    assert extra.startswith("Encrypt=yes;TrustServerCertificate=yes;APP=")
    assert "test-cluster-host-id" in extra.split(";", 2)[-1]

    # and with no existing value the APP keyword stands alone
    settings["DATABASES__default__OPTIONS__extra_params"] = ""
    extra = merge_application_name(settings)["DATABASES__default__OPTIONS__extra_params"]
    assert extra.startswith("APP=awx-")
