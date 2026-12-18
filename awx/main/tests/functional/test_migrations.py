"""One forward migration journey, shared by PostgreSQL, SQLite, and MSSQL checks.

Keep regression data and assertions at their historical migration checkpoints.
Splitting this into separate tests repeats database creation and migration replay.
When squashing old migrations, update the checkpoints and retire obsolete cases,
but keep the final smoke test of every installed app's migration leaves.
"""

from pathlib import Path
from unittest import mock
from uuid import uuid4

import pytest

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.utils.timezone import now
from django_test_migrations.migrator import Migrator


@pytest.fixture
def migrator(django_db_blocker, django_db_use_migrations, django_test_environment, tmp_path):
    """Own a fresh database without pytest-django's migrate/flush lifecycle.

    Keep it separate from the ordinary suite's database, including when this
    module runs alongside other tests. Always create and destroy it, even with
    --reuse-db, so there is only one migration pass and no inherited schema.
    """
    if not django_db_use_migrations:
        pytest.skip('--nomigrations was specified')

    original_connection_settings = connection.settings_dict
    original_database_settings = settings.DATABASES['default']
    if connection.vendor == 'sqlite':
        database_name = str(tmp_path / 'migrations.sqlite3')
    else:
        database_name = f'test_awx_migrations_{uuid4().hex[:12]}'
    database_settings = {
        **original_connection_settings,
        'TEST': {**original_connection_settings['TEST'], 'NAME': database_name},
    }

    with django_db_blocker.unblock():
        connection.close()
        connection.settings_dict = database_settings
        settings.DATABASES['default'] = database_settings
        try:
            # Retain Django's backend-specific database creation, but do not
            # migrate or sync models before the journey. Restore the command
            # immediately: all migrations and post_migrate hooks below are real.
            with mock.patch('django.core.management.commands.migrate.Command.handle', return_value=None):
                connection.creation.create_test_db(verbosity=0, autoclobber=True, serialize=False, keepdb=False)
            yield Migrator()
        finally:
            try:
                # Creation failures must never cause the original DB to be dropped.
                if connection.settings_dict['NAME'] == database_name and (connection.vendor != 'sqlite' or Path(database_name).exists()):
                    connection.creation.destroy_test_db(verbosity=0, keepdb=False)
            finally:
                connection.close()
                connection.settings_dict = original_connection_settings
                settings.DATABASES['default'] = original_database_settings


@pytest.mark.migration_test
def test_migrations(migrator):
    # No initial migration/reset: even django_migrations must be absent here.
    assert connection.introspection.table_names() == []
    # New cases should insert data before their checkpoint, then only move forward.
    state = migrator.apply_tested_migration(('main', '0180_add_hostmetric_fields'))
    Instance = state.apps.get_model('main', 'Instance')
    Instance.objects.create(hostname='foobar', node_type='control')

    old_state = migrator.apply_tested_migration(('main', '0188_add_bitbucket_dc_webhook'))
    Instance = old_state.apps.get_model('main', 'Instance')
    for i in range(3):
        Instance.objects.create(hostname=f'foobar{i}', node_type='hop')
    foo = Instance.objects.create(hostname='foo', node_type='execution', listener_port=1234)
    bar = Instance.objects.create(hostname='bar', node_type='execution', listener_port=None)
    bar.peers.add(foo)
    new_state = migrator.apply_tested_migration(
        ('main', '0189_inbound_hop_nodes'),
    )
    Instance = new_state.apps.get_model('main', 'Instance')
    ReceptorAddress = new_state.apps.get_model('main', 'ReceptorAddress')
    # We can now test how our migration worked, new field is there:
    assert ReceptorAddress.objects.filter(address='foo', port=1234).count() == 1
    assert not ReceptorAddress.objects.filter(address='bar').exists()
    bar = Instance.objects.get(hostname='bar')
    fooaddr = ReceptorAddress.objects.get(address='foo')
    bar_peers = bar.peers.all()
    assert len(bar_peers) == 1
    assert fooaddr in bar_peers

    old_state = migrator.apply_tested_migration(('main', '0190_alter_inventorysource_source_and_more'))
    Organization = old_state.apps.get_model('main', 'Organization')
    Team = old_state.apps.get_model('main', 'Team')
    User = old_state.apps.get_model('auth', 'User')
    org = Organization.objects.create(name='arbitrary-org', created=now(), modified=now())
    user = User.objects.create(username='random-user')
    org.read_role.members.add(user)
    org.member_role.members.add(user)

    team = Team.objects.create(name='arbitrary-team', organization=org, created=now(), modified=now())
    team.member_role.members.add(user)

    # Exercise successful migration and corrective backfill with separate users
    # in the same dataset, before the original RBAC migration.
    Role = old_state.apps.get_model('main', 'Role')
    auditor = User.objects.create(username='already-auditor')
    missed_auditor = User.objects.create(username='missed-auditor')
    system_auditor_role, _ = Role.objects.get_or_create(singleton_name='system_auditor', defaults={'role_field': 'system_auditor'})
    system_auditor_role.members.add(auditor, missed_auditor)

    new_state = migrator.apply_tested_migration(
        ('main', '0192_custom_roles'),
    )
    RoleUserAssignment = new_state.apps.get_model('dab_rbac', 'RoleUserAssignment')
    for auditor_id in (auditor.id, missed_auditor.id):
        assert RoleUserAssignment.objects.filter(user=auditor_id, role_definition__name='Platform Auditor').count() == 1

    assert RoleUserAssignment.objects.filter(user=user.id, object_id=org.id).exists()
    assert RoleUserAssignment.objects.filter(user=user.id, role_definition__name='Organization Member', object_id=org.id).exists()
    assert RoleUserAssignment.objects.filter(user=user.id, role_definition__name='Team Member', object_id=team.id).exists()

    # Regression testing for bug that comes from current vs past models mismatch
    RoleDefinition = new_state.apps.get_model('dab_rbac', 'RoleDefinition')
    assert not RoleDefinition.objects.filter(name='Organization Organization Admin').exists()
    # Test special cases in managed role creation
    assert not RoleDefinition.objects.filter(name='Organization Team Admin').exists()
    assert not RoleDefinition.objects.filter(name='Organization InstanceGroup Admin').exists()
    # Test that a removed EE model permission has been deleted
    new_state = migrator.apply_tested_migration(
        ('main', '0195_EE_permissions'),
    )
    DABPermission = new_state.apps.get_model('dab_rbac', 'DABPermission')
    assert not DABPermission.objects.filter(codename='view_executionenvironment').exists()

    # Test create a Project with a duplicate name
    Organization = new_state.apps.get_model('main', 'Organization')
    Project = new_state.apps.get_model('main', 'Project')
    WorkflowJobTemplate = new_state.apps.get_model('main', 'WorkflowJobTemplate')
    org = Organization.objects.create(name='duplicate-obj-organization', created=now(), modified=now())
    proj_ids = []
    for i in range(3):
        proj = Project.objects.create(name='duplicate-project-name', organization=org, created=now(), modified=now())
        proj_ids.append(proj.id)

    # Test create WorkflowJobTemplate with duplicate names
    wfjt_ids = []
    for i in range(3):
        wfjt = WorkflowJobTemplate.objects.create(name='duplicate-workflow-name', organization=org, created=now(), modified=now())
        wfjt_ids.append(wfjt.id)

    # The uniqueness rules will not apply to InventorySource
    Inventory = new_state.apps.get_model('main', 'Inventory')
    InventorySource = new_state.apps.get_model('main', 'InventorySource')
    inv = Inventory.objects.create(name='migration-test-inv', organization=org, created=now(), modified=now())
    InventorySource.objects.create(name='migration-test-src', source='file', inventory=inv, organization=org, created=now(), modified=now())

    # Apply migration 0200 which should rename duplicates
    new_state = migrator.apply_tested_migration(
        ('main', '0200_template_name_constraint'),
    )

    # Get the models from the new state for verification
    Project = new_state.apps.get_model('main', 'Project')
    WorkflowJobTemplate = new_state.apps.get_model('main', 'WorkflowJobTemplate')
    InventorySource = new_state.apps.get_model('main', 'InventorySource')

    for i, proj_id in enumerate(proj_ids):
        proj = Project.objects.get(id=proj_id)
        if i == 0:
            assert proj.name == 'duplicate-project-name'
        else:
            assert proj.name != 'duplicate-project-name'
            assert proj.name.startswith('duplicate-project-name')

    # Verify WorkflowJobTemplate duplicates are renamed
    for i, wfjt_id in enumerate(wfjt_ids):
        wfjt = WorkflowJobTemplate.objects.get(id=wfjt_id)
        if i == 0:
            assert wfjt.name == 'duplicate-workflow-name'
        else:
            assert wfjt.name != 'duplicate-workflow-name'
            assert wfjt.name.startswith('duplicate-workflow-name')

    # The inventory source had this field set to avoid the constrains
    inv_src = InventorySource.objects.get(name='migration-test-src')
    assert inv_src.org_unique is False
    for proj in Project.objects.all():
        assert proj.org_unique is True

    # Piggyback test for the new credential types
    validate_exists = ['GitHub App Installation Access Token Lookup', 'Terraform backend configuration']
    CredentialType = new_state.apps.get_model('main', 'CredentialType')
    # simulate an upgrade by deleting existing types with these names
    for expected_name in validate_exists:
        ct = CredentialType.objects.filter(name=expected_name).first()
        if ct:
            ct.delete()

    new_state = migrator.apply_tested_migration(
        ('main', '0201_create_managed_creds'),
    )

    CredentialType = new_state.apps.get_model('main', 'CredentialType')
    for expected_name in validate_exists:
        assert CredentialType.objects.filter(name=expected_name).exists(), (
            f'Could not find {expected_name} credential type name, all names: {list(CredentialType.objects.values_list("name", flat=True))}'
        )

    # Verify the system_administrator role exists
    Role = new_state.apps.get_model('main', 'Role')
    assert Role.objects.filter(singleton_name='system_administrator', role_field='system_administrator').exists(), (
        "expected to find a system_administrator singleton role"
    )

    old_state = migrator.apply_tested_migration(('main', '0203_remove_team_of_teams'))

    # Get the CredentialType model from the historical state.
    CredentialType = old_state.apps.get_model('main', 'CredentialType')

    # Create a CredentialType with the old, problematic 'namespace' value
    CredentialType.objects.create(
        name='Legacy GitHub App Credential',
        kind='external',
        namespace='github_app',  # The namespace that causes the KeyError in the registry lookup
        managed=True,
        created=now(),
        modified=now(),
    )

    # Apply the migration that includes the fix (0204_squashed_deletions).
    new_state = migrator.apply_tested_migration(('main', '0204_squashed_deletions'))

    # Verify that the CredentialType with the old 'kind' no longer exists
    # and the 'kind' has been updated to the new value.
    CredentialType = new_state.apps.get_model('main', 'CredentialType')  # Get CredentialType model from the new state

    # Assertion 1: The CredentialType with the old 'github_app' kind should no longer exist.
    assert not CredentialType.objects.filter(namespace='github_app').exists(), (
        "CredentialType with old 'github_app' kind should no longer exist after migration."
    )

    # Assertion 2: The CredentialType should now exist with the new 'github_app_lookup' kind
    # and retain its original name.
    assert CredentialType.objects.filter(namespace='github_app_lookup', name='Legacy GitHub App Credential').exists(), (
        "CredentialType should be updated to 'github_app_lookup' and retain its name."
    )

    # Simulate the original 0192 bug immediately before its corrective migration.
    state = migrator.apply_tested_migration(('main', '0209_alter_skip_tags_to_textfield'))
    RoleUserAssignment = state.apps.get_model('dab_rbac', 'RoleUserAssignment')
    RoleUserAssignment.objects.filter(user=missed_auditor.id, role_definition__name='Platform Auditor').delete()
    assert not RoleUserAssignment.objects.filter(user=missed_auditor.id, role_definition__name='Platform Auditor').exists()
    assert RoleUserAssignment.objects.filter(user=auditor.id, role_definition__name='Platform Auditor').count() == 1

    state = migrator.apply_tested_migration(('main', '0210_fix_system_auditor_migration'))
    RoleUserAssignment = state.apps.get_model('dab_rbac', 'RoleUserAssignment')
    for auditor_id in (auditor.id, missed_auditor.id):
        assert RoleUserAssignment.objects.filter(user=auditor_id, role_definition__name='Platform Auditor').count() == 1

    # Cover every app's latest migration, including independent branches of the
    # graph. The last item of a sorted migration plan alone is not sufficient.
    state = migrator.apply_tested_migration(MigrationLoader(connection).graph.leaf_nodes())
    Instance = state.apps.get_model('main', 'Instance')
    assert Instance.objects.filter(hostname='foobar').count() == 1

    # Run post_migrate hooks on the completed schema, without replaying migrations.
    call_command('migrate', verbosity=0)
