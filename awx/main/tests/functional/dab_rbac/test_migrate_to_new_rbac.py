import pytest
from django.apps import apps

from ansible_base.rbac.models import RoleUserAssignment

from awx.main.models import Credential, Team, User
from awx.main.migrations._dab_rbac import create_permissions_as_operation, migrate_to_new_rbac, setup_managed_role_definitions


@pytest.mark.django_db
def test_migrate_to_new_rbac_skips_roles_with_deleted_objects(credentialtype_aws, organization):
    """
    Regression test for https://github.com/ansible/awx/issues/15634

    Legacy Role rows can outlive the object they point to because the generic
    foreign key does not cascade. migrate_to_new_rbac must skip those stale
    roles instead of aborting with DoesNotExist, while still migrating roles
    whose objects exist.
    """
    user = User.objects.create_user(username='rbac-migration-user')

    # A legacy role whose content object was deleted without the role being
    # removed, as seen on upgraded installs.
    stale_cred = Credential.objects.create(
        credential_type=credentialtype_aws, name='stale-cred', inputs={'username': 'something', 'password': 'secret'}, organization=organization
    )
    stale_cred.admin_role.members.add(user)
    stale_cred_id = stale_cred.id
    stale_cred.delete()

    # A valid role that must still be migrated.
    valid_cred = Credential.objects.create(
        credential_type=credentialtype_aws, name='valid-cred', inputs={'username': 'something', 'password': 'secret'}, organization=organization
    )
    valid_cred.admin_role.members.add(user)

    # A role with a team parent whose team was deleted.
    team = Team.objects.create(name='stale-team', organization=organization)
    valid_cred.admin_role.parents.add(team.member_role)
    team.delete()

    # Run the same data migrations that 0192_custom_roles runs.
    create_permissions_as_operation(apps, None)
    setup_managed_role_definitions(apps, None)
    migrate_to_new_rbac(apps, None)

    assert RoleUserAssignment.objects.filter(user=user, object_id=valid_cred.id, role_definition__name='Credential Admin').exists()
    assert not RoleUserAssignment.objects.filter(object_id=stale_cred_id).exists()
