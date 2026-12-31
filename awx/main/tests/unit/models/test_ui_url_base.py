from django.test import override_settings

from awx.main.models.jobs import Job
from awx.main.models.unified_jobs import get_ui_url_base

PLACEHOLDER = 'https://platformhost'


def test_placeholder_falls_back_to_gateway_url():
    with override_settings(
        TOWER_URL_BASE=PLACEHOLDER,
        RESOURCE_SERVER={'URL': 'https://gateway.example.com', 'SECRET': 'x'},
    ):
        assert get_ui_url_base() == 'https://gateway.example.com'


def test_placeholder_without_resource_server_keeps_placeholder():
    with override_settings(TOWER_URL_BASE=PLACEHOLDER, RESOURCE_SERVER={}):
        assert get_ui_url_base() == PLACEHOLDER


def test_missing_resource_server_keeps_placeholder():
    with override_settings(TOWER_URL_BASE=PLACEHOLDER):
        assert get_ui_url_base() == PLACEHOLDER


def test_custom_tower_url_base_wins_over_resource_server():
    with override_settings(
        TOWER_URL_BASE='https://tower.example.com',
        RESOURCE_SERVER={'URL': 'https://gateway.example.com'},
    ):
        assert get_ui_url_base() == 'https://tower.example.com'


def test_job_ui_url_uses_gateway_fallback():
    # AAP-87127: notification payloads embed get_ui_url(); on 2.5+ installs
    # TOWER_URL_BASE keeps its placeholder while the gateway URL is available
    # via RESOURCE_SERVER, so the link was unresolvable.
    with override_settings(
        TOWER_URL_BASE=PLACEHOLDER,
        RESOURCE_SERVER={'URL': 'https://gateway.example.com', 'SECRET': 'x'},
    ):
        job = Job(pk=42)
        assert job.get_ui_url() == 'https://gateway.example.com/jobs/playbook/42'


def test_job_ui_url_keeps_custom_tower_url_base():
    with override_settings(
        TOWER_URL_BASE='https://tower.example.com',
        RESOURCE_SERVER={'URL': 'https://gateway.example.com'},
    ):
        job = Job(pk=42)
        assert job.get_ui_url() == 'https://tower.example.com/jobs/playbook/42'
