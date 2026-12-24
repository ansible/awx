import pytest
from django.core.management import call_command

from awx.main.models import CredentialType, Organization


@pytest.mark.django_db
def test_preload_data_uses_galaxy_api_token_type(admin_user):
    "Preload data must pick the Galaxy API token type even when another credential type shares kind='galaxy'."
    CredentialType.setup_tower_managed_defaults()
    CredentialType.objects.create(kind='galaxy', name='Another Galaxy Type', managed=False)
    assert CredentialType.objects.filter(kind='galaxy').count() > 1

    call_command('create_preload_data')

    org = Organization.objects.get(name='Default')
    galaxy_credential = org.galaxy_credentials.get()
    assert galaxy_credential.credential_type.namespace == 'galaxy_api_token'
