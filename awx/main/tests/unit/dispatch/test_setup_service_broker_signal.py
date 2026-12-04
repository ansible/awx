"""Tests for the post_migrate receiver that provisions the Service Broker.

The receiver's contract: provision the default database alias after forward
migrations only, and let every provisioning failure fail ``migrate`` — the
failure contract of a migration, not a warning.
"""

from unittest import mock

import pytest

from django.apps import apps


def _signal_kwargs(**overrides):
    """post_migrate signal kwargs as Django's migrate command sends them."""
    kwargs = {
        "sender": None,
        "app_config": apps.get_app_config("main"),
        "verbosity": 0,
        "interactive": False,
        "using": "default",
        "plan": [],
    }
    kwargs.update(overrides)
    return kwargs


def test_receiver_provisions_default_alias():
    from awx.main.signals_service_broker import setup_service_broker

    with mock.patch("awx.main.signals_service_broker.provision_service_broker") as provision:
        setup_service_broker(**_signal_kwargs())
    provision.assert_called_once_with(using="default")


def test_receiver_skips_when_plan_absent():
    """flush also emits post_migrate, without a plan — must not provision."""
    from awx.main.signals_service_broker import setup_service_broker

    kwargs = _signal_kwargs()
    del kwargs["plan"]
    with mock.patch("awx.main.signals_service_broker.provision_service_broker") as provision:
        setup_service_broker(**kwargs)
    provision.assert_not_called()


def test_receiver_skips_rollback_plan():
    from awx.main.signals_service_broker import setup_service_broker

    with mock.patch("awx.main.signals_service_broker.provision_service_broker") as provision:
        setup_service_broker(**_signal_kwargs(plan=[(mock.Mock(), True)]))
    provision.assert_not_called()


def test_receiver_provisions_on_forward_plan():
    from awx.main.signals_service_broker import setup_service_broker

    with mock.patch("awx.main.signals_service_broker.provision_service_broker") as provision:
        setup_service_broker(**_signal_kwargs(plan=[(mock.Mock(), False), (mock.Mock(), False)]))
    provision.assert_called_once_with(using="default")


def test_receiver_skips_non_default_alias():
    from awx.main.signals_service_broker import setup_service_broker

    with mock.patch("awx.main.signals_service_broker.provision_service_broker") as provision:
        setup_service_broker(**_signal_kwargs(using="other"))
    provision.assert_not_called()


def test_receiver_propagates_provisioning_failure():
    """A provisioning failure fails migrate — the migration failure contract."""
    from awx.main.signals_service_broker import setup_service_broker

    exc = RuntimeError("provisioning failed")
    patch = mock.patch("awx.main.signals_service_broker.provision_service_broker", side_effect=exc)
    with patch, pytest.raises(RuntimeError, match="provisioning failed"):
        setup_service_broker(**_signal_kwargs())
