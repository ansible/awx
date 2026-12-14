import re

from unittest import mock  # noqa
import pytest

from django.utils.encoding import smart_str

from awx.main.models import ActivityStream, AdHocCommand, Credential, CredentialType, Job, JobTemplate, InventorySource, Organization, Project, WorkflowJobNode
from awx.main.utils import decrypt_field
from awx.api.versioning import reverse

EXAMPLE_PRIVATE_KEY = '-----BEGIN PRIVATE KEY-----\nxyz==\n-----END PRIVATE KEY-----'
EXAMPLE_ENCRYPTED_PRIVATE_KEY = '-----BEGIN PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nxyz==\n-----END PRIVATE KEY-----'

#
# user credential creation
#


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_user_credential_via_credentials_list(post, get, alice, credentialtype_ssh, setup_managed_roles, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'user': alice.id,
        'name': 'Some name',
    }
    before = Credential.objects.count()
    response = post(reverse('api:credential_list'), params, alice)
    if allow_user_owned:
        assert response.status_code == 201
        assert ActivityStream.objects.filter(credential__pk=response.data['id'], operation='create').exists()
        response = get(reverse('api:credential_list'), alice)
        assert response.status_code == 200
        assert response.data['count'] == 1
    else:
        assert response.status_code == 403
        assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' in str(response.data['detail'])
        assert Credential.objects.count() == before
        assert not Credential.objects.filter(name='Some name').exists()
        response = get(reverse('api:credential_list'), alice)
        assert response.status_code == 200
        assert response.data['count'] == 0
        assert 'Some name' not in [row['name'] for row in response.data['results']]


@pytest.mark.django_db
def test_credential_validation_error_with_bad_user(post, admin, credentialtype_ssh):
    params = {'credential_type': 1, 'inputs': {'username': 'someusername'}, 'user': 'asdf', 'name': 'Some name'}
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 400
    assert response.data['user'][0] == 'Incorrect type. Expected pk value, received str.'


@pytest.mark.django_db
def test_credential_validation_error_with_no_owner_field(post, admin, credentialtype_ssh):
    params = {
        'credential_type': credentialtype_ssh.id,
        'inputs': {'username': 'someusername'},
        'name': 'Some name',
    }
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 400
    assert response.data['detail'][0] == "Missing 'user', 'team', or 'organization'."


@pytest.mark.django_db
def test_credential_validation_error_with_multiple_owner_fields(post, admin, alice, team, organization, credentialtype_ssh):
    params = {
        'credential_type': credentialtype_ssh.id,
        'inputs': {'username': 'someusername'},
        'team': team.id,
        'user': alice.id,
        'organization': organization.id,
        'name': 'Some name',
    }
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 400
    assert response.data['detail'][0] == ("Only one of 'user', 'team', or 'organization' should be provided, received organization, team, user fields.")


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_user_credential_via_user_credentials_list(post, get, alice, credentialtype_ssh, setup_managed_roles, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'user': alice.id,
        'name': 'Some name',
    }
    response = post(reverse('api:user_credentials_list', kwargs={'pk': alice.pk}), params, alice)
    if allow_user_owned:
        assert response.status_code == 201
        response = get(reverse('api:user_credentials_list', kwargs={'pk': alice.pk}), alice)
        assert response.status_code == 200
        assert response.data['count'] == 1
    else:
        assert response.status_code == 403
        assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' in str(response.data['detail'])


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_user_credential_via_credentials_list_xfail(post, alice, bob, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'user': bob.id,
        'name': 'Some name',
    }
    response = post(reverse('api:credential_list'), params, alice)
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_user_credential_via_user_credentials_list_xfail(post, alice, bob, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'user': bob.id,
        'name': 'Some name',
    }
    response = post(reverse('api:user_credentials_list', kwargs={'pk': bob.pk}), params, alice)
    assert response.status_code == 403


#
# team credential creation
#


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_team_credential(post, get, team, organization, org_admin, team_member, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'team': team.id,
        'name': 'Some name',
    }
    response = post(reverse('api:credential_list'), params, org_admin)
    assert response.status_code == 201

    response = get(reverse('api:team_credentials_list', kwargs={'pk': team.pk}), team_member)
    assert response.status_code == 200
    assert response.data['count'] == 1

    # Assure that credential's organization is implictly set to team's org
    assert response.data['results'][0]['summary_fields']['organization']['id'] == team.organization.id


@pytest.mark.django_db
def test_create_team_credential_via_team_credentials_list(post, get, team, org_admin, team_member, credentialtype_ssh):
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'team': team.id,
        'name': 'Some name',
    }
    response = post(reverse('api:team_credentials_list', kwargs={'pk': team.pk}), params, org_admin)
    assert response.status_code == 201

    response = get(reverse('api:team_credentials_list', kwargs={'pk': team.pk}), team_member)
    assert response.status_code == 200
    assert response.data['count'] == 1


@pytest.mark.django_db
def test_create_team_credential_by_urelated_user_xfail(post, team, organization, alice, team_member):
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'team': team.id,
        'organization': organization.id,
        'name': 'Some name',
    }
    response = post(reverse('api:credential_list'), params, alice)
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_team_credential_by_team_member_xfail(post, team, organization, alice, team_member, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    # Members can't add credentials, only org admins.. for now?
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'team': team.id,
        'organization': organization.id,
        'name': 'Some name',
    }
    response = post(reverse('api:credential_list'), params, team_member)
    assert response.status_code == 403


#
# Permission granting
#


@pytest.mark.django_db
def test_grant_org_credential_to_org_user_through_role_users(post, credential, organization, org_admin, org_member):
    credential.organization = organization
    credential.save()
    response = post(reverse('api:role_users_list', kwargs={'pk': credential.use_role.id}), {'id': org_member.id}, org_admin)
    assert response.status_code == 204


@pytest.mark.django_db
def test_grant_org_credential_to_org_user_through_user_roles(post, credential, organization, org_admin, org_member):
    credential.organization = organization
    credential.save()
    response = post(reverse('api:user_roles_list', kwargs={'pk': org_member.id}), {'id': credential.use_role.id}, org_admin)
    assert response.status_code == 204


@pytest.mark.django_db
def test_grant_org_credential_to_non_org_user_through_role_users(post, credential, organization, org_admin, alice):
    # NOTE: this endpoint is going away soon
    credential.organization = organization
    credential.save()
    response = post(reverse('api:role_users_list', kwargs={'pk': credential.use_role.id}), {'id': alice.id}, org_admin)
    assert response.status_code == 400


@pytest.mark.django_db
def test_grant_org_credential_to_non_org_user_through_user_roles(post, credential, organization, org_admin, alice):
    # NOTE: this endpoint is going away soon
    credential.organization = organization
    credential.save()
    response = post(reverse('api:user_roles_list', kwargs={'pk': alice.id}), {'id': credential.use_role.id}, org_admin)
    assert response.status_code == 400


@pytest.mark.django_db
def test_grant_private_credential_to_user_through_role_users(post, credential, alice, bob):
    # NOTE: this endpoint is going away soon
    credential.admin_role.members.add(alice)
    response = post(reverse('api:role_users_list', kwargs={'pk': credential.use_role.id}), {'id': bob.id}, alice)
    assert response.status_code == 403


@pytest.mark.django_db
def test_grant_private_credential_to_org_user_through_role_users(post, credential, org_admin, org_member):
    # NOTE: this endpoint is going away soon
    credential.admin_role.members.add(org_admin)
    response = post(reverse('api:role_users_list', kwargs={'pk': credential.use_role.id}), {'id': org_member.id}, org_admin)
    assert response.status_code == 204


@pytest.mark.django_db
def test_sa_grant_private_credential_to_user_through_role_users(post, credential, admin, bob):
    # but system admins can
    response = post(reverse('api:role_users_list', kwargs={'pk': credential.use_role.id}), {'id': bob.id}, admin)
    assert response.status_code == 204


@pytest.mark.django_db
def test_grant_private_credential_to_user_through_user_roles(post, credential, alice, bob):
    # NOTE: this endpoint is going away soon
    credential.admin_role.members.add(alice)
    response = post(reverse('api:user_roles_list', kwargs={'pk': bob.id}), {'id': credential.use_role.id}, alice)
    assert response.status_code == 403


@pytest.mark.django_db
def test_grant_private_credential_to_org_user_through_user_roles(post, credential, org_admin, org_member):
    # NOTE: this endpoint is going away soon
    credential.admin_role.members.add(org_admin)
    response = post(reverse('api:user_roles_list', kwargs={'pk': org_member.id}), {'id': credential.use_role.id}, org_admin)
    assert response.status_code == 204


@pytest.mark.django_db
def test_sa_grant_private_credential_to_user_through_user_roles(post, credential, admin, bob):
    # but system admins can
    response = post(reverse('api:user_roles_list', kwargs={'pk': bob.id}), {'id': credential.use_role.id}, admin)
    assert response.status_code == 204


@pytest.mark.django_db
def test_grant_org_credential_to_team_through_role_teams(post, credential, organization, org_admin, org_auditor, team):
    assert org_auditor not in credential.read_role
    credential.organization = organization
    credential.save()
    response = post(reverse('api:role_teams_list', kwargs={'pk': credential.use_role.id}), {'id': team.id}, org_admin)
    assert response.status_code == 204
    assert org_auditor in credential.read_role


@pytest.mark.django_db
def test_grant_org_credential_to_team_through_team_roles(post, credential, organization, org_admin, org_auditor, team):
    assert org_auditor not in credential.read_role
    credential.organization = organization
    credential.save()
    response = post(reverse('api:team_roles_list', kwargs={'pk': team.id}), {'id': credential.use_role.id}, org_admin)
    assert response.status_code == 204
    assert org_auditor in credential.read_role


@pytest.mark.django_db
def test_sa_grant_private_credential_to_team_through_role_teams(post, credential, admin, team):
    # NOTE: this endpoint is going away soon
    response = post(reverse('api:role_teams_list', kwargs={'pk': credential.use_role.id}), {'id': team.id}, admin)
    assert response.status_code == 204


@pytest.mark.django_db
def test_grant_credential_to_team_different_organization_through_role_teams(post, get, credential, organizations, admin, org_admin, team, team_member):
    # NOTE: this endpoint is going away soon
    orgs = organizations(2)
    credential.organization = orgs[0]
    credential.save()
    team.organization = orgs[1]
    team.save()

    # Non-superuser (org_admin) trying cross-org assignment should be denied
    response = post(reverse('api:role_teams_list', kwargs={'pk': credential.use_role.id}), {'id': team.id}, org_admin)
    assert response.status_code == 400
    assert "You cannot grant credential access to a Team not in the credentials' organization" in str(response.data['detail'])

    # Superuser (admin) can do cross-org assignment
    response = post(reverse('api:role_teams_list', kwargs={'pk': credential.use_role.id}), {'id': team.id}, admin)
    assert response.status_code == 204

    assert credential.use_role in team.member_role.children.all()
    assert team_member in credential.read_role
    assert team_member in credential.use_role
    assert team_member not in credential.admin_role


@pytest.mark.django_db
def test_grant_credential_to_team_different_organization(post, get, credential, organizations, admin, org_admin, team, team_member):
    # NOTE: this endpoint is going away soon
    orgs = organizations(2)
    credential.organization = orgs[0]
    credential.save()
    team.organization = orgs[1]
    team.save()

    # Non-superuser (org_admin) trying cross-org assignment should be denied
    response = post(reverse('api:team_roles_list', kwargs={'pk': team.id}), {'id': credential.use_role.id}, org_admin)
    assert response.status_code == 400
    assert "You cannot grant credential access to a Team not in the credentials' organization" in str(response.data['detail'])

    # Superuser (system admin) can do cross-org assignment
    response = post(reverse('api:team_roles_list', kwargs={'pk': team.id}), {'id': credential.use_role.id}, admin)
    assert response.status_code == 204

    assert credential.use_role in team.member_role.children.all()

    assert team_member in credential.read_role
    assert team_member in credential.use_role
    assert team_member not in credential.admin_role

    # Team member can see the credential in API
    response = get(reverse('api:team_credentials_list', kwargs={'pk': team.id}), team_member)
    assert response.status_code == 200
    assert response.data['count'] == 1
    assert response.data['results'][0]['id'] == credential.id

    # Team member can see the credential in general credentials API
    response = get(reverse('api:credential_list'), team_member)
    assert response.status_code == 200
    assert any(cred['id'] == credential.id for cred in response.data['results'])


@pytest.mark.django_db
def test_sa_grant_private_credential_to_team_through_team_roles(post, credential, admin, team):
    # not even a system admin can grant a private cred to a team though
    response = post(reverse('api:role_teams_list', kwargs={'pk': team.id}), {'id': credential.use_role.id}, admin)
    assert response.status_code == 400


#
# organization credentials
#


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_org_credential_as_not_admin(post, organization, org_member, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'name': 'Some name',
        'organization': organization.id,
    }
    response = post(reverse('api:credential_list'), params, org_member)
    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_create_org_credential_as_admin(post, organization, org_admin, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'name': 'Some name',
        'organization': organization.id,
    }
    response = post(reverse('api:credential_list'), params, org_admin)
    assert response.status_code == 201


_OMIT = object()


def _user_owned_payload(credential_type, owner, name, inputs=None, organization=_OMIT):
    payload = {
        'credential_type': credential_type.pk,
        'inputs': inputs if inputs is not None else {'username': 'someusername'},
        'user': owner.pk,
        'name': name,
    }
    if organization is not _OMIT:
        payload['organization'] = organization
    return payload


@pytest.mark.django_db
@pytest.mark.parametrize('persona', ['rando', 'system_auditor', 'org_auditor'])
@pytest.mark.parametrize('allow_user_owned', [False, True])
@pytest.mark.parametrize('by_user_sublist', [False, True])
def test_user_owned_create_follows_setting(post, request, credentialtype_ssh, persona, allow_user_owned, by_user_sublist, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    caller = request.getfixturevalue(persona)
    params = _user_owned_payload(credentialtype_ssh, caller, 'personal-%s' % persona)
    if by_user_sublist:
        url = reverse('api:user_credentials_list', kwargs={'pk': caller.pk})
    else:
        url = reverse('api:credential_list')
    response = post(url, params, caller)
    if allow_user_owned:
        assert response.status_code == 201
    else:
        assert response.status_code == 403
        assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' in str(response.data['detail'])


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
@pytest.mark.parametrize('by_user_sublist', [False, True])
def test_superuser_user_owned_create(post, admin, alice, credentialtype_ssh, allow_user_owned, by_user_sublist, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    for owner in (admin, alice):
        params = _user_owned_payload(credentialtype_ssh, owner, 'su-%s-%s' % (owner.username, by_user_sublist))
        if by_user_sublist:
            url = reverse('api:user_credentials_list', kwargs={'pk': owner.pk})
        else:
            url = reverse('api:credential_list')
        response = post(url, params, admin)
        assert response.status_code == 201


@pytest.mark.django_db
@pytest.mark.parametrize('manage_org_auth', [False, True])
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_org_admin_user_owned_create(post, org_admin, org_member, credentialtype_ssh, manage_org_auth, allow_user_owned, settings):
    settings.MANAGE_ORGANIZATION_AUTH = manage_org_auth
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    for owner, name in ((org_admin, 'org-admin-self'), (org_member, 'org-admin-member')):
        response = post(reverse('api:credential_list'), _user_owned_payload(credentialtype_ssh, owner, name), org_admin)
        if allow_user_owned:
            assert response.status_code == 201
        else:
            assert response.status_code == 403
            assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' in str(response.data['detail'])


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_credential_admin_user_owned_and_org_creates(post, organization, alice, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    organization.credential_admin_role.members.add(alice)
    personal = _user_owned_payload(credentialtype_ssh, alice, 'cred-admin-personal')
    response = post(reverse('api:credential_list'), personal, alice)
    if allow_user_owned:
        assert response.status_code == 201
    else:
        assert response.status_code == 403
        assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' in str(response.data['detail'])
    org_params = {
        'credential_type': credentialtype_ssh.pk,
        'inputs': {'username': 'someusername'},
        'name': 'cred-admin-org',
        'organization': organization.pk,
    }
    assert post(reverse('api:credential_list'), org_params, alice).status_code == 201


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_user_in_two_orgs_create_scope(post, alice, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    admin_org = Organization.objects.create(name='admin-org')
    member_org = Organization.objects.create(name='member-org')
    cred_admin_org = Organization.objects.create(name='cred-admin-org')
    admin_org.member_role.members.add(alice)
    admin_org.admin_role.members.add(alice)
    member_org.member_role.members.add(alice)
    cred_admin_org.credential_admin_role.members.add(alice)

    personal = post(reverse('api:credential_list'), _user_owned_payload(credentialtype_ssh, alice, 'two-org-personal'), alice)
    if allow_user_owned:
        assert personal.status_code == 201
    else:
        assert personal.status_code == 403

    member_only = {
        'credential_type': credentialtype_ssh.pk,
        'inputs': {'username': 'someusername'},
        'name': 'member-only-org',
        'organization': member_org.pk,
    }
    assert post(reverse('api:credential_list'), member_only, alice).status_code == 403
    for org, name in ((admin_org, 'admin-org-cred'), (cred_admin_org, 'cred-admin-org-cred')):
        params = {
            'credential_type': credentialtype_ssh.pk,
            'inputs': {'username': 'someusername'},
            'name': name,
            'organization': org.pk,
        }
        assert post(reverse('api:credential_list'), params, alice).status_code == 201


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_non_superuser_missing_owner_stays_forbidden(post, alice, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {'credential_type': credentialtype_ssh.pk, 'inputs': {'username': 'someusername'}, 'name': 'no-owner'}
    assert post(reverse('api:credential_list'), params, alice).status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_superuser_user_and_organization_is_invalid(post, admin, alice, organization, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': credentialtype_ssh.pk,
        'inputs': {'username': 'someusername'},
        'user': alice.pk,
        'organization': organization.pk,
        'name': 'user-and-org',
    }
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_non_superuser_string_user_stays_bad_request(post, alice, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': credentialtype_ssh.pk,
        'inputs': {'username': 'someusername'},
        'user': 'asdf',
        'name': 'string-user',
    }
    response = post(reverse('api:credential_list'), params, alice)
    assert response.status_code == 400
    assert 'Bad data found in related field user.' in str(response.data['detail'])


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_null_organization_with_user_is_user_owned(post, alice, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = _user_owned_payload(credentialtype_ssh, alice, 'null-org', organization=None)
    response = post(reverse('api:credential_list'), params, alice)
    if allow_user_owned:
        assert response.status_code == 201
    else:
        assert response.status_code == 403
        assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' in str(response.data['detail'])


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_superuser_null_user_without_organization_is_invalid(post, admin, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    params = {
        'credential_type': credentialtype_ssh.pk,
        'inputs': {'username': 'someusername'},
        'user': None,
        'name': 'null-user',
    }
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize('kind', ['machine', 'vault'])
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_user_owned_create_ignores_credential_type(post, alice, credentialtype_ssh, credentialtype_vault, kind, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    if kind == 'machine':
        params = _user_owned_payload(credentialtype_ssh, alice, 'type-machine', inputs={'username': 'someusername'})
    else:
        params = _user_owned_payload(credentialtype_vault, alice, 'type-vault', inputs={'vault_password': 'secret'})
    response = post(reverse('api:credential_list'), params, alice)
    if allow_user_owned:
        assert response.status_code == 201
    else:
        assert response.status_code == 403


@pytest.mark.django_db
def test_credential_list_options_still_advertises_post(options, rando, admin):
    for user in (rando, admin):
        response = options(reverse('api:credential_list'), user, expect=200)
        assert 'POST' in response.data['actions']


@pytest.mark.django_db
def test_existing_user_owned_credential_stays_usable(get, patch, delete, alice, bob, credentialtype_ssh, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = False
    cred = Credential.objects.create(credential_type=credentialtype_ssh, name='existing-personal', inputs={'username': 'someone'})
    cred.admin_role.members.add(alice)
    detail_url = reverse('api:credential_detail', kwargs={'pk': cred.pk})
    assert get(detail_url, alice).status_code == 200
    assert patch(detail_url, {'description': 'still mine'}, alice).status_code == 200
    assert patch(detail_url, {'inputs': {'username': 'someone-else'}}, alice).status_code == 200
    listing = get(reverse('api:credential_list'), bob)
    assert cred.pk not in [row['id'] for row in listing.data['results']]
    assert get(detail_url, bob).status_code == 403
    assert delete(detail_url, alice).status_code == 204


@pytest.mark.django_db
def test_managed_credential_modify_and_delete_stay_forbidden(patch, delete, admin, credentialtype_ssh, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = False
    cred = Credential.objects.create(credential_type=credentialtype_ssh, name='managed-cred', inputs={'username': 'someone'}, managed=True)
    detail_url = reverse('api:credential_detail', kwargs={'pk': cred.pk})
    patched = patch(detail_url, {'description': 'nope'}, admin)
    assert patched.status_code == 403
    assert 'Modifications not allowed for managed credentials' in str(patched.data['detail'])
    removed = delete(detail_url, admin)
    assert removed.status_code == 403
    assert 'Deletion not allowed for managed credentials' in str(removed.data['detail'])


@pytest.mark.django_db
def test_user_owned_credential_setting_is_superuser_only(get, patch, alice, admin):
    url = reverse('api:setting_singleton_detail', kwargs={'category_slug': 'system'})
    denied = patch(url, {'ALLOW_USER_OWNED_CREDENTIAL_CREATION': True}, alice)
    assert denied.status_code == 403
    assert patch(url, {'ALLOW_USER_OWNED_CREDENTIAL_CREATION': True}, admin).status_code == 200
    assert get(url, admin).data['ALLOW_USER_OWNED_CREDENTIAL_CREATION'] is True
    assert patch(url, {'ALLOW_USER_OWNED_CREDENTIAL_CREATION': False}, admin).status_code == 200
    assert get(url, admin).data['ALLOW_USER_OWNED_CREDENTIAL_CREATION'] is False


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_org_admin_patch_clears_credential_organization(patch, org_credential, org_admin, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    response = patch(reverse('api:credential_detail', kwargs={'pk': org_credential.pk}), {'organization': None}, org_admin)
    org_credential.refresh_from_db()
    if allow_user_owned:
        assert response.status_code == 200
        assert org_credential.organization_id is None
    else:
        assert response.status_code == 403
        assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' in str(response.data['detail'])
        assert org_credential.organization_id is not None


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_credential_object_admin_cannot_clear_organization(patch, org_credential, alice, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    org_credential.admin_role.members.add(alice)
    response = patch(reverse('api:credential_detail', kwargs={'pk': org_credential.pk}), {'organization': None}, alice)
    assert response.status_code == 403
    assert 'ALLOW_USER_OWNED_CREDENTIAL_CREATION' not in str(response.data)
    org_credential.refresh_from_db()
    assert org_credential.organization_id is not None


@pytest.mark.django_db
@pytest.mark.parametrize('allow_user_owned', [False, True])
def test_org_admin_does_not_see_member_user_owned_credential(get, org_admin, org_member, credentialtype_ssh, allow_user_owned, settings):
    settings.ALLOW_USER_OWNED_CREDENTIAL_CREATION = allow_user_owned
    cred = Credential.objects.create(credential_type=credentialtype_ssh, name='personal-cred', inputs={'username': 'someone'})
    cred.admin_role.members.add(org_member)
    listing = get(reverse('api:credential_list'), org_admin)
    assert listing.status_code == 200
    assert cred.pk not in [row['id'] for row in listing.data['results']]
    detail = get(reverse('api:credential_detail', kwargs={'pk': cred.pk}), org_admin)
    assert detail.status_code == 403


@pytest.mark.django_db
def test_credential_detail(post, get, organization, org_admin, credentialtype_ssh):
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'name': 'Some name',
        'organization': organization.id,
    }
    response = post(reverse('api:credential_list'), params, org_admin)
    assert response.status_code == 201
    response = get(reverse('api:credential_detail', kwargs={'pk': response.data['id']}), org_admin)
    assert response.status_code == 200
    summary_fields = response.data['summary_fields']
    assert 'organization' in summary_fields
    related_fields = response.data['related']
    assert 'organization' in related_fields


@pytest.mark.django_db
def test_list_created_org_credentials(post, get, organization, org_admin, org_member, credentialtype_ssh):
    params = {
        'credential_type': 1,
        'inputs': {'username': 'someusername'},
        'name': 'Some name',
        'organization': organization.id,
    }
    response = post(reverse('api:credential_list'), params, org_admin)
    assert response.status_code == 201

    response = get(reverse('api:credential_list'), org_admin)
    assert response.status_code == 200
    assert response.data['count'] == 1

    response = get(reverse('api:credential_list'), org_member)
    assert response.status_code == 200
    assert response.data['count'] == 0

    response = get(reverse('api:organization_credential_list', kwargs={'pk': organization.pk}), org_admin)
    assert response.status_code == 200
    assert response.data['count'] == 1

    response = get(reverse('api:organization_credential_list', kwargs={'pk': organization.pk}), org_member)
    assert response.status_code == 200
    assert response.data['count'] == 0


@pytest.mark.parametrize('order_by', ('password', '-password', 'password,pk', '-password,pk'))
@pytest.mark.django_db
def test_list_cannot_order_by_encrypted_field(post, get, organization, org_admin, credentialtype_ssh, order_by):
    for i, password in enumerate(('abc', 'def', 'xyz')):
        post(reverse('api:credential_list'), {'organization': organization.id, 'name': 'C%d' % i, 'password': password}, org_admin, expect=400)

    get(reverse('api:credential_list'), org_admin, QUERY_STRING='order_by=%s' % order_by, expect=400)


@pytest.mark.django_db
def test_inputs_cannot_contain_extra_fields(get, post, organization, admin, credentialtype_ssh):
    params = {
        'name': 'Best credential ever',
        'organization': organization.id,
        'credential_type': credentialtype_ssh.pk,
        'inputs': {'invalid_field': 'foo'},
    }
    response = post(reverse('api:credential_list'), params, admin, expect=400)
    assert "'invalid_field' was unexpected" in response.data['inputs'][0]


@pytest.mark.django_db
@pytest.mark.parametrize('field_value', ['', None, False])
def test_falsey_field_data(get, post, organization, admin, field_value):
    net = CredentialType.defaults['net']()
    net.save()
    params = {
        'name': 'Best credential ever',
        'credential_type': net.pk,
        'organization': organization.id,
        'inputs': {'username': 'joe-user', 'authorize': field_value},
    }
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['authorize'] is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    'kind, extraneous',
    [
        ['net', 'authorize_password'],
    ],
)
def test_field_dependencies(get, post, organization, admin, kind, extraneous):
    _type = CredentialType.defaults[kind]()
    _type.save()
    params = {'name': 'Best credential ever', 'credential_type': _type.pk, 'organization': organization.id, 'inputs': {extraneous: 'not needed'}}
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 400
    assert re.search('cannot be set unless .+ is set.', smart_str(response.content))

    assert Credential.objects.count() == 0


#
# SCM Credentials
#
@pytest.mark.django_db
def test_scm_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'username': 'some_username',
            'password': 'some_password',
            'ssh_key_data': EXAMPLE_ENCRYPTED_PRIVATE_KEY,
            'ssh_key_unlock': 'some_key_unlock',
        },
    }
    scm = CredentialType.defaults['scm']()
    scm.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['username'] == 'some_username'
    assert decrypt_field(cred, 'password') == 'some_password'
    assert decrypt_field(cred, 'ssh_key_data') == EXAMPLE_ENCRYPTED_PRIVATE_KEY
    assert decrypt_field(cred, 'ssh_key_unlock') == 'some_key_unlock'


@pytest.mark.django_db
def test_ssh_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'password': 'secret',
        },
    }
    ssh = CredentialType.defaults['ssh']()
    ssh.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.credential_type == ssh
    assert decrypt_field(cred, 'password') == 'secret'


#
# Vault Credentials
#
@pytest.mark.django_db
def test_vault_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'vault_password': 'some_password',
        },
    }
    vault = CredentialType.defaults['vault']()
    vault.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert decrypt_field(cred, 'vault_password') == 'some_password'


@pytest.mark.django_db
def test_vault_password_required(post, organization, admin):
    vault = CredentialType.defaults['vault']()
    vault.save()
    response = post(
        reverse('api:credential_list'), {'credential_type': vault.pk, 'organization': organization.id, 'name': 'Best credential ever', 'inputs': {}}, admin
    )
    assert response.status_code == 201
    assert Credential.objects.count() == 1

    # vault_password must be specified by launch time
    j = Job()
    j.save()
    j.credentials.add(Credential.objects.first())
    assert j.pre_start() == (False, None)
    assert 'required fields (vault_password)' in j.job_explanation


@pytest.mark.django_db
def test_vault_id_immutable(post, patch, organization, admin):
    vault = CredentialType.defaults['vault']()
    vault.save()
    response = post(
        reverse('api:credential_list'),
        {
            'credential_type': vault.pk,
            'organization': organization.id,
            'name': 'Best credential ever',
            'inputs': {'vault_id': 'password', 'vault_password': 'password'},
        },
        admin,
    )
    assert response.status_code == 201
    assert Credential.objects.count() == 1
    response = patch(
        reverse('api:credential_detail', kwargs={'pk': response.data['id']}), {'inputs': {'vault_id': 'password2', 'vault_password': 'password'}}, admin
    )
    assert response.status_code == 400
    assert response.data['inputs'][0] == 'Vault IDs cannot be changed once they have been created.'


@pytest.mark.django_db
def test_patch_without_vault_id_valid(post, patch, organization, admin):
    vault = CredentialType.defaults['vault']()
    vault.save()
    response = post(
        reverse('api:credential_list'),
        {
            'credential_type': vault.pk,
            'organization': organization.id,
            'name': 'Best credential ever',
            'inputs': {'vault_id': 'password', 'vault_password': 'password'},
        },
        admin,
    )
    assert response.status_code == 201
    assert Credential.objects.count() == 1
    response = patch(reverse('api:credential_detail', kwargs={'pk': response.data['id']}), {'name': 'worst_credential_ever'}, admin)
    assert response.status_code == 200


#
# Net Credentials
#
@pytest.mark.django_db
def test_net_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'username': 'some_username',
            'password': 'some_password',
            'ssh_key_data': EXAMPLE_ENCRYPTED_PRIVATE_KEY,
            'ssh_key_unlock': 'some_key_unlock',
            'authorize': True,
            'authorize_password': 'some_authorize_password',
        },
    }
    net = CredentialType.defaults['net']()
    net.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['username'] == 'some_username'
    assert decrypt_field(cred, 'password') == 'some_password'
    assert decrypt_field(cred, 'ssh_key_data') == EXAMPLE_ENCRYPTED_PRIVATE_KEY
    assert decrypt_field(cred, 'ssh_key_unlock') == 'some_key_unlock'
    assert decrypt_field(cred, 'authorize_password') == 'some_authorize_password'
    assert cred.inputs['authorize'] is True


#
# GCE Credentials
#
@pytest.mark.django_db
def test_gce_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'username': 'some_username',
            'project': 'some_project',
            'ssh_key_data': EXAMPLE_PRIVATE_KEY,
        },
    }
    gce = CredentialType.defaults['gce']()
    gce.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['username'] == 'some_username'
    assert cred.inputs['project'] == 'some_project'
    assert decrypt_field(cred, 'ssh_key_data') == EXAMPLE_PRIVATE_KEY


#
# Azure Resource Manager
#
@pytest.mark.django_db
def test_azure_rm_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'subscription': 'some_subscription',
            'username': 'some_username',
            'password': 'some_password',
            'client': 'some_client',
            'secret': 'some_secret',
            'tenant': 'some_tenant',
        },
    }
    azure_rm = CredentialType.defaults['azure_rm']()
    azure_rm.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['subscription'] == 'some_subscription'
    assert cred.inputs['username'] == 'some_username'
    assert decrypt_field(cred, 'password') == 'some_password'
    assert cred.inputs['client'] == 'some_client'
    assert decrypt_field(cred, 'secret') == 'some_secret'
    assert cred.inputs['tenant'] == 'some_tenant'


#
# RH Satellite6 Credentials
#
@pytest.mark.django_db
def test_satellite6_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'host': 'some_host',
            'username': 'some_username',
            'password': 'some_password',
        },
    }
    sat6 = CredentialType.defaults['satellite6']()
    sat6.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['host'] == 'some_host'
    assert cred.inputs['username'] == 'some_username'
    assert decrypt_field(cred, 'password') == 'some_password'


#
# RH Insights Credentials
#
@pytest.mark.django_db
def test_insights_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {
            'username': 'some_username',
            'password': 'some_password',
        },
    }
    sat6 = CredentialType.defaults['insights']()
    sat6.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['username'] == 'some_username'
    assert decrypt_field(cred, 'password') == 'some_password'


#
# AWS Credentials
#
@pytest.mark.django_db
def test_aws_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Best credential ever',
        'inputs': {'username': 'some_username', 'password': 'some_password', 'security_token': 'abc123'},
    }
    aws = CredentialType.defaults['aws']()
    aws.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['username'] == 'some_username'
    assert decrypt_field(cred, 'password') == 'some_password'
    assert decrypt_field(cred, 'security_token') == 'abc123'


@pytest.mark.django_db
def test_aws_create_fail_required_fields(post, organization, admin):
    params = {'credential_type': 1, 'name': 'Best credential ever', 'inputs': {}}
    aws = CredentialType.defaults['aws']()
    aws.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201
    assert Credential.objects.count() == 1

    # username and password must be specified by launch time
    j = Job()
    j.save()
    j.credentials.add(Credential.objects.first())
    assert j.pre_start() == (False, None)
    assert 'required fields (password, username)' in j.job_explanation


#
# VMware vCenter Credentials
#
@pytest.mark.django_db
def test_vmware_create_ok(post, organization, admin):
    params = {'credential_type': 1, 'name': 'Best credential ever', 'inputs': {'host': 'some_host', 'username': 'some_username', 'password': 'some_password'}}
    vmware = CredentialType.defaults['vmware']()
    vmware.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['host'] == 'some_host'
    assert cred.inputs['username'] == 'some_username'
    assert decrypt_field(cred, 'password') == 'some_password'


@pytest.mark.django_db
def test_vmware_create_fail_required_fields(post, organization, admin):
    params = {'credential_type': 1, 'name': 'Best credential ever', 'inputs': {}}
    vmware = CredentialType.defaults['vmware']()
    vmware.save()
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201
    assert Credential.objects.count() == 1

    # username, password, and host must be specified by launch time
    j = Job()
    j.save()
    j.credentials.add(Credential.objects.first())
    assert j.pre_start() == (False, None)
    assert 'required fields (host, password, username)' in j.job_explanation


#
# Openstack Credentials
#
@pytest.mark.django_db
def test_openstack_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'inputs': {
            'username': 'some_user',
            'password': 'some_password',
            'project': 'some_project',
            'host': 'some_host',
        },
    }
    openstack = CredentialType.defaults['openstack']()
    openstack.save()
    params['kind'] = 'openstack'
    params['name'] = 'Best credential ever'
    params['organization'] = organization.id
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201


@pytest.mark.django_db
@pytest.mark.parametrize(
    'verify_ssl, expected',
    [
        [None, True],
        [True, True],
        [False, False],
    ],
)
def test_openstack_verify_ssl(get, post, organization, admin, verify_ssl, expected):
    openstack = CredentialType.defaults['openstack']()
    openstack.save()
    inputs = {
        'username': 'some_user',
        'password': 'some_password',
        'project': 'some_project',
        'host': 'some_host',
    }
    if verify_ssl is not None:
        inputs['verify_ssl'] = verify_ssl
    params = {'credential_type': openstack.id, 'inputs': inputs, 'name': 'Best credential ever', 'organization': organization.id}
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    cred = Credential.objects.get(pk=response.data['id'])
    assert cred.get_input('verify_ssl') == expected


@pytest.mark.django_db
def test_openstack_create_fail_required_fields(post, organization, admin):
    openstack = CredentialType.defaults['openstack']()
    openstack.save()
    params = {
        'credential_type': 1,
        'inputs': {},
        'kind': 'openstack',
        'name': 'Best credential ever',
        'organization': organization.id,
    }
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    # username, password, host, and project must be specified by launch time
    j = Job()
    j.save()
    j.credentials.add(Credential.objects.first())
    assert j.pre_start() == (False, None)
    assert 'required fields (host, password, project, username)' in j.job_explanation


@pytest.mark.django_db
def test_field_removal(put, organization, admin, credentialtype_ssh):
    params = {
        'name': 'Best credential ever',
        'credential_type': 1,
        'inputs': {
            'username': 'joe',
            'password': '',
        },
    }
    cred = Credential(
        credential_type=credentialtype_ssh, name='Best credential ever', organization=organization, inputs={'username': 'jim', 'password': 'secret'}
    )
    cred.save()

    params['organization'] = organization.id
    response = put(reverse('api:credential_detail', kwargs={'pk': cred.pk}), params, admin)
    assert response.status_code == 200

    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['username'] == 'joe'
    assert 'password' not in cred.inputs


@pytest.mark.django_db
@pytest.mark.parametrize(
    'relation, related_obj',
    [
        ['ad_hoc_commands', AdHocCommand()],
        ['unifiedjobs', Job()],
        ['unifiedjobtemplates', JobTemplate()],
        ['unifiedjobtemplates', InventorySource(source='ec2')],
        ['projects', Project()],
        ['workflowjobnodes', WorkflowJobNode()],
    ],
)
def test_credential_type_mutability(patch, organization, admin, credentialtype_ssh, credentialtype_aws, relation, related_obj):
    cred = Credential(
        credential_type=credentialtype_ssh, name='Best credential ever', organization=organization, inputs={'username': 'jim', 'password': 'pass'}
    )
    cred.save()

    related_obj.save()
    getattr(cred, relation).add(related_obj)

    def _change_credential_type():
        return patch(
            reverse('api:credential_detail', kwargs={'pk': cred.pk}),
            {'credential_type': credentialtype_aws.pk, 'inputs': {'username': 'jim', 'password': 'pass'}},
            admin,
        )

    response = _change_credential_type()
    assert response.status_code == 400
    expected = ['You cannot change the credential type of the credential, as it may break the functionality of the resources using it.']
    assert response.data['credential_type'] == expected

    response = patch(reverse('api:credential_detail', kwargs={'pk': cred.pk}), {'name': 'Worst credential ever'}, admin)
    assert response.status_code == 200
    assert Credential.objects.get(pk=cred.pk).name == 'Worst credential ever'

    related_obj.delete()
    response = _change_credential_type()
    assert response.status_code == 200


@pytest.mark.django_db
def test_vault_credential_type_mutability(patch, organization, admin, credentialtype_ssh, credentialtype_vault):
    cred = Credential(
        credential_type=credentialtype_vault,
        name='Best credential ever',
        organization=organization,
        inputs={
            'vault_password': 'some-vault',
        },
    )
    cred.save()

    jt = JobTemplate()
    jt.save()
    jt.credentials.add(cred)

    def _change_credential_type():
        return patch(
            reverse('api:credential_detail', kwargs={'pk': cred.pk}),
            {'credential_type': credentialtype_ssh.pk, 'inputs': {'username': 'jim', 'password': 'pass'}},
            admin,
        )

    response = _change_credential_type()
    assert response.status_code == 400
    expected = ['You cannot change the credential type of the credential, as it may break the functionality of the resources using it.']
    assert response.data['credential_type'] == expected

    response = patch(reverse('api:credential_detail', kwargs={'pk': cred.pk}), {'name': 'Worst credential ever'}, admin)
    assert response.status_code == 200
    assert Credential.objects.get(pk=cred.pk).name == 'Worst credential ever'

    jt.delete()
    response = _change_credential_type()
    assert response.status_code == 200


@pytest.mark.django_db
def test_cloud_credential_type_mutability(patch, organization, admin, credentialtype_ssh, credentialtype_aws):
    cred = Credential(
        credential_type=credentialtype_aws, name='Best credential ever', organization=organization, inputs={'username': 'jim', 'password': 'pass'}
    )
    cred.save()

    jt = JobTemplate()
    jt.save()
    jt.credentials.add(cred)

    def _change_credential_type():
        return patch(
            reverse('api:credential_detail', kwargs={'pk': cred.pk}),
            {'credential_type': credentialtype_ssh.pk, 'inputs': {'username': 'jim', 'password': 'pass'}},
            admin,
        )

    response = _change_credential_type()
    assert response.status_code == 400
    expected = ['You cannot change the credential type of the credential, as it may break the functionality of the resources using it.']
    assert response.data['credential_type'] == expected

    response = patch(reverse('api:credential_detail', kwargs={'pk': cred.pk}), {'name': 'Worst credential ever'}, admin)
    assert response.status_code == 200
    assert Credential.objects.get(pk=cred.pk).name == 'Worst credential ever'

    jt.delete()
    response = _change_credential_type()
    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize('field', ['password', 'ssh_key_data'])
def test_secret_fields_cannot_be_special_encrypted_variable(post, organization, admin, credentialtype_ssh, field):
    params = {
        'name': 'Best credential ever',
        'credential_type': credentialtype_ssh.id,
        'inputs': {
            'username': 'joe',
            field: '$encrypted$',
        },
        'organization': organization.id,
    }
    response = post(reverse('api:credential_list'), params, admin, status=400)
    assert str(response.data['inputs'][0]) == f'$encrypted$ is a reserved keyword, and cannot be used for {field}.'


@pytest.mark.django_db
def test_ssh_unlock_needed(put, organization, admin, credentialtype_ssh):
    params = {
        'name': 'Best credential ever',
        'credential_type': 1,
        'inputs': {
            'username': 'joe',
            'ssh_key_data': '$encrypted$',
        },
    }
    cred = Credential(
        credential_type=credentialtype_ssh,
        name='Best credential ever',
        organization=organization,
        inputs={'username': 'joe', 'ssh_key_data': EXAMPLE_ENCRYPTED_PRIVATE_KEY, 'ssh_key_unlock': 'unlock'},
    )
    cred.save()

    params['organization'] = organization.id
    response = put(reverse('api:credential_detail', kwargs={'pk': cred.pk}), params, admin)
    assert response.status_code == 400
    assert response.data['inputs']['ssh_key_unlock'] == ['must be set when SSH key is encrypted.']


@pytest.mark.django_db
def test_ssh_unlock_not_needed(put, organization, admin, credentialtype_ssh):
    params = {
        'name': 'Best credential ever',
        'credential_type': 1,
        'inputs': {
            'username': 'joe',
            'ssh_key_data': '$encrypted$',
            'ssh_key_unlock': 'superfluous-key-unlock',
        },
    }
    cred = Credential(
        credential_type=credentialtype_ssh,
        name='Best credential ever',
        organization=organization,
        inputs={
            'username': 'joe',
            'ssh_key_data': EXAMPLE_PRIVATE_KEY,
        },
    )
    cred.save()

    params['organization'] = organization.id
    response = put(reverse('api:credential_detail', kwargs={'pk': cred.pk}), params, admin)
    assert response.status_code == 400
    assert response.data['inputs']['ssh_key_unlock'] == ['should not be set when SSH key is not encrypted.']


@pytest.mark.django_db
def test_ssh_unlock_with_prior_value(put, organization, admin, credentialtype_ssh):
    params = {
        'name': 'Best credential ever',
        'credential_type': 1,
        'inputs': {
            'username': 'joe',
            'ssh_key_data': '$encrypted$',
            'ssh_key_unlock': 'new-unlock',
        },
    }
    cred = Credential(
        credential_type=credentialtype_ssh,
        name='Best credential ever',
        organization=organization,
        inputs={'username': 'joe', 'ssh_key_data': EXAMPLE_ENCRYPTED_PRIVATE_KEY, 'ssh_key_unlock': 'old-unlock'},
    )
    cred.save()

    params['organization'] = organization.id
    response = put(reverse('api:credential_detail', kwargs={'pk': cred.pk}), params, admin)
    assert response.status_code == 200

    cred = Credential.objects.all()[:1].get()
    assert decrypt_field(cred, 'ssh_key_unlock') == 'new-unlock'


@pytest.mark.django_db
def test_ssh_bad_key_unlock_not_checked(put, organization, admin, credentialtype_ssh):
    params = {
        'name': 'Best credential ever',
        'credential_type': 1,
        'inputs': {
            'username': 'oscar',
            'ssh_key_data': 'invalid-key',
            'ssh_key_unlock': 'unchecked-unlock',
        },
    }
    cred = Credential(
        credential_type=credentialtype_ssh,
        name='Best credential ever',
        organization=organization,
        inputs={
            'username': 'oscar',
            'ssh_key_data': 'invalid-key',
            'ssh_key_unlock': 'unchecked-unlock',
        },
    )
    cred.save()

    params['organization'] = organization.id
    response = put(reverse('api:credential_detail', kwargs={'pk': cred.pk}), params, admin)
    assert response.status_code == 400
    assert response.data['inputs']['ssh_key_data'] == ['Invalid certificate or key: invalid-key...']
    assert 'ssh_key_unlock' not in response.data['inputs']


#
# test secret encryption/decryption
#


@pytest.mark.django_db
def test_secret_encryption_on_create(get, post, organization, admin, credentialtype_ssh):
    params = {
        'credential_type': 1,
        'inputs': {
            'username': 'joe',
            'password': 'secret',
        },
        'name': 'Best credential ever',
        'organization': organization.id,
    }
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    response = get(reverse('api:credential_list'), admin)
    assert response.status_code == 200
    assert response.data['count'] == 1
    cred = response.data['results'][0]
    assert cred['inputs']['username'] == 'joe'
    assert cred['inputs']['password'] == '$encrypted$'

    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['password'].startswith('$encrypted$UTF8$AES')
    assert decrypt_field(cred, 'password') == 'secret'


@pytest.mark.django_db
def test_secret_encryption_on_update(get, post, patch, organization, admin, credentialtype_ssh):
    params = {'inputs': {'username': 'joe', 'password': 'secret'}}
    response = post(
        reverse('api:credential_list'),
        {
            'name': 'Best credential ever',
            'organization': organization.id,
            'credential_type': 1,
            'inputs': {
                'username': 'joe',
            },
        },
        admin,
    )
    assert response.status_code == 201

    response = patch(reverse('api:credential_detail', kwargs={'pk': 1}), params, admin)
    assert response.status_code == 200

    response = get(reverse('api:credential_list'), admin)
    assert response.status_code == 200
    assert response.data['count'] == 1
    cred = response.data['results'][0]
    assert cred['inputs']['username'] == 'joe'
    assert cred['inputs']['password'] == '$encrypted$'

    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['password'].startswith('$encrypted$UTF8$AES')
    assert decrypt_field(cred, 'password') == 'secret'


@pytest.mark.django_db
def test_secret_encryption_previous_value(patch, organization, admin, credentialtype_ssh):
    params = {
        'inputs': {
            'username': 'joe',
            'password': '$encrypted$',
        }
    }
    cred = Credential(
        credential_type=credentialtype_ssh, name='Best credential ever', organization=organization, inputs={'username': 'jim', 'password': 'secret'}
    )
    cred.save()

    assert decrypt_field(cred, 'password') == 'secret'
    response = patch(reverse('api:credential_detail', kwargs={'pk': cred.pk}), params, admin)
    assert response.status_code == 200

    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['username'] == 'joe'
    assert cred.inputs['password'].startswith('$encrypted$UTF8$AES')
    assert decrypt_field(cred, 'password') == 'secret'


@pytest.mark.django_db
def test_custom_credential_type_create(get, post, organization, admin):
    credential_type = CredentialType(
        kind='cloud', name='MyCloud', inputs={'fields': [{'id': 'api_token', 'label': 'API Token', 'type': 'string', 'secret': True}]}
    )
    credential_type.save()
    params = {'name': 'Best credential ever', 'organization': organization.pk, 'credential_type': credential_type.pk, 'inputs': {'api_token': 'secret'}}
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    response = get(reverse('api:credential_list'), admin)
    assert response.status_code == 200
    assert response.data['count'] == 1
    cred = response.data['results'][0]
    assert cred['inputs']['api_token'] == '$encrypted$'

    cred = Credential.objects.all()[:1].get()
    assert cred.inputs['api_token'].startswith('$encrypted$UTF8$AES')
    assert decrypt_field(cred, 'api_token') == 'secret'


@pytest.mark.django_db
def test_galaxy_create_ok(post, organization, admin):
    params = {
        'credential_type': 1,
        'name': 'Galaxy credential',
        'inputs': {
            'url': 'https://galaxy.ansible.com',
            'token': 'some_galaxy_token',
        },
    }
    galaxy = CredentialType.defaults['galaxy_api_token']()
    galaxy.save()
    params['user'] = admin.id
    params['credential_type'] = galaxy.pk
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 201

    assert Credential.objects.count() == 1
    cred = Credential.objects.all()[:1].get()
    assert cred.credential_type == galaxy
    assert cred.inputs['url'] == 'https://galaxy.ansible.com'
    assert decrypt_field(cred, 'token') == 'some_galaxy_token'


#
# misc xfail conditions
#


@pytest.mark.django_db
def test_create_credential_missing_user_team_org_xfail(post, admin, credentialtype_ssh):
    params = {'name': 'Some name', 'credential_type': 1, 'inputs': {'username': 'someusername'}}
    # Must specify one of user, team, or organization
    response = post(reverse('api:credential_list'), params, admin)
    assert response.status_code == 400


@pytest.mark.parametrize(
    'url, status, msg',
    [
        ('foo.com', 400, 'Invalid URL: Missing url scheme (http, https, etc.)'),
        ('https://[dead:beef', 400, 'Invalid IPv6 URL'),
        ('http:domain:8080', 400, 'Invalid URL: http:domain:8080'),
        ('http:/domain:8080', 400, 'Invalid URL: http:/domain:8080'),
        ('http://foo.com', 201, None),
    ],
)
@pytest.mark.django_db
def test_create_credential_with_invalid_url_xfail(post, organization, admin, url, status, msg):
    credential_type = CredentialType(
        kind='test', name='MyTestCredentialType', inputs={'fields': [{'id': 'server_url', 'label': 'Server Url', 'type': 'string', 'format': 'url'}]}
    )
    credential_type.save()

    params = {'name': 'Second Best Credential Ever', 'organization': organization.pk, 'credential_type': credential_type.pk, 'inputs': {'server_url': url}}
    endpoint = reverse('api:credential_list')
    response = post(endpoint, params, admin)
    assert response.status_code == status
    if status != 201:
        assert response.data['inputs']['server_url'] == [msg]


@pytest.mark.django_db
def test_external_credential_rbac_test_endpoint(post, alice, external_credential):
    url = reverse('api:credential_external_test', kwargs={'pk': external_credential.pk})
    data = {'metadata': {'key': 'some_key'}}

    external_credential.read_role.members.add(alice)
    assert post(url, data, alice).status_code == 403

    external_credential.use_role.members.add(alice)
    assert post(url, data, alice).status_code == 202


#
# CleanTextMixin on Credential.inputs (AAP-78694)
#
# Nested JSON strings always go through Tier 2. These tests only assert which
# keys are skipped: credential_type.secret_fields are excluded per-request via
# instance excluded_json_keys; everything else is still validated.
#

UNSAFE_INPUT = '<script>x</script>'


@pytest.fixture
def enforce_clean_text():
    with mock.patch('ansible_base.lib.serializers.mixins.get_setting', return_value=True):
        yield


@pytest.mark.django_db
def test_credential_inputs_rejects_unsafe_non_secret_key(post, admin, credentialtype_ssh, enforce_clean_text):
    assert 'username' not in credentialtype_ssh.secret_fields
    response = post(
        reverse('api:credential_list'),
        {
            'name': 'ssh-cleantext-username',
            'credential_type': credentialtype_ssh.id,
            'user': admin.id,
            'inputs': {'username': UNSAFE_INPUT, 'password': UNSAFE_INPUT},
        },
        admin,
    )
    assert response.status_code == 400
    assert 'username' in response.data['inputs']
    assert 'password' not in response.data['inputs']


@pytest.mark.django_db
def test_credential_inputs_skips_secret_keys(post, admin, credentialtype_ssh, enforce_clean_text):
    assert 'password' in credentialtype_ssh.secret_fields
    response = post(
        reverse('api:credential_list'),
        {
            'name': 'ssh-cleantext-password',
            'credential_type': credentialtype_ssh.id,
            'user': admin.id,
            'inputs': {'username': 'ok-user', 'password': UNSAFE_INPUT},
        },
        admin,
    )
    assert response.status_code == 201


@pytest.mark.django_db
def test_credential_inputs_secret_fields_follow_custom_type_schema(post, admin, organization, enforce_clean_text):
    credential_type = CredentialType(
        kind='cloud',
        name='CustomCleanTextType',
        inputs={
            'fields': [
                {'id': 'endpoint', 'label': 'Endpoint', 'type': 'string'},
                {'id': 'token', 'label': 'Token', 'type': 'string', 'secret': True},
            ]
        },
    )
    credential_type.save()
    assert credential_type.secret_fields == ['token']

    rejected = post(
        reverse('api:credential_list'),
        {
            'name': 'custom-cleantext-endpoint',
            'organization': organization.pk,
            'credential_type': credential_type.pk,
            'inputs': {'endpoint': UNSAFE_INPUT, 'token': 'ok-token'},
        },
        admin,
    )
    assert rejected.status_code == 400
    assert 'endpoint' in rejected.data['inputs']
    assert 'token' not in rejected.data['inputs']

    accepted = post(
        reverse('api:credential_list'),
        {
            'name': 'custom-cleantext-token',
            'organization': organization.pk,
            'credential_type': credential_type.pk,
            'inputs': {'endpoint': 'https://example.invalid', 'token': UNSAFE_INPUT},
        },
        admin,
    )
    assert accepted.status_code == 201
