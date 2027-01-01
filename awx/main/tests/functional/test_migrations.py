import datetime

import pytest

from django_test_migrations.plan import all_migrations, nodes_to_tuples
from django.db import connection
from django.db.utils import IntegrityError
from django.utils.timezone import now

"""
Most tests that live in here can probably be deleted at some point. They are mainly
for a developer. When AWX versions that users upgrade from falls out of support that
is when migration tests can be deleted. This is also a good time to squash. Squashing
will likely mess with the tests that live here.
The smoke test should be kept in here. The smoke test ensures that our migrations
continue to work when sqlite is the backing database (vs. the default DB of postgres).
"""


@pytest.mark.django_db
class TestMigrationSmoke:
    def test_happy_path(self, migrator):
        """
        This smoke test runs all the migrations.
        Example of how to use django-test-migration to invoke particular migration(s)
        while weaving in object creation and assertions.
        Note that this is more than just an example. It is a smoke test because it runs ALL
        the migrations. Our "normal" unit tests subvert the migrations running because it is slow.
        """
        migration_nodes = all_migrations('default')
        migration_tuples = nodes_to_tuples(migration_nodes)
        final_migration = migration_tuples[-1]
        migrator.apply_initial_migration(('main', None))
        # I just picked a newish migration at the time of writing this.
        # If someone from the future finds themselves here because the are squashing migrations
        # it is fine to change the 0180_... below to some other newish migration
        intermediate_state = migrator.apply_tested_migration(('main', '0180_add_hostmetric_fields'))
        Instance = intermediate_state.apps.get_model('main', 'Instance')
        # Create any old object in the database
        Instance.objects.create(hostname='foobar', node_type='control')
        final_state = migrator.apply_tested_migration(final_migration)
        Instance = final_state.apps.get_model('main', 'Instance')
        assert Instance.objects.filter(hostname='foobar').count() == 1

    def test_receptor_address(self, migrator):
        old_state = migrator.apply_initial_migration(('main', '0188_add_bitbucket_dc_webhook'))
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

    def test_migrate_DAB_RBAC(self, migrator):
        old_state = migrator.apply_initial_migration(('main', '0190_alter_inventorysource_source_and_more'))
        Organization = old_state.apps.get_model('main', 'Organization')
        Team = old_state.apps.get_model('main', 'Team')
        User = old_state.apps.get_model('auth', 'User')
        org = Organization.objects.create(name='arbitrary-org', created=now(), modified=now())
        user = User.objects.create(username='random-user')
        org.read_role.members.add(user)
        org.member_role.members.add(user)

        team = Team.objects.create(name='arbitrary-team', organization=org, created=now(), modified=now())
        team.member_role.members.add(user)

        new_state = migrator.apply_tested_migration(
            ('main', '0192_custom_roles'),
        )
        RoleUserAssignment = new_state.apps.get_model('dab_rbac', 'RoleUserAssignment')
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


@pytest.mark.django_db
class TestGithubAppBug:
    """
    Tests that `awx-manage createsuperuser` runs successfully after
    the `github_app` CredentialType kind is updated to `github_app_lookup`
    via the migration.
    """

    def test_after_github_app_kind_migration(self, migrator):
        """
        Verifies that `createsuperuser` does not raise a KeyError
        after the 0204_squashed_deletions migration (which includes
        the `update_github_app_kind` logic) is applied.
        """
        # 1. Apply migrations up to the point *before* the 0204_squashed_deletions migration.
        # This simulates the state where the problematic CredentialType might exist.
        # We use 0203_remove_team_of_teams as the direct predecessor.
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


@pytest.mark.django_db
class TestSystemAuditorMigration:
    def test_system_auditor_migrated_to_platform_auditor(self, migrator):
        """
        The bug in 0192 used a stale loop variable `role` instead of
        `old_system_auditor`, so system_auditor members were not granted
        Platform Auditor. With the fix applied, they should be.
        """
        old_state = migrator.apply_initial_migration(('main', '0190_alter_inventorysource_source_and_more'))
        User = old_state.apps.get_model('auth', 'User')
        Role = old_state.apps.get_model('main', 'Role')

        user = User.objects.create(username='sys-auditor-user')
        system_auditor_role, _ = Role.objects.get_or_create(singleton_name='system_auditor', defaults={'role_field': 'system_auditor'})
        system_auditor_role.members.add(user)

        new_state = migrator.apply_tested_migration(('main', '0192_custom_roles'))
        RoleUserAssignment = new_state.apps.get_model('dab_rbac', 'RoleUserAssignment')

        assert RoleUserAssignment.objects.filter(user=user.id, role_definition__name='Platform Auditor').exists(), (
            "system_auditor member should have been granted Platform Auditor"
        )

    def test_fix_system_auditor_migration_backfills_missing(self, migrator):
        """
        Migration 0210 should backfill Platform Auditor for any
        system_auditor members who were missed by the original migration.
        """
        state = migrator.apply_initial_migration(('main', '0190_alter_inventorysource_source_and_more'))
        User = state.apps.get_model('auth', 'User')
        Role = state.apps.get_model('main', 'Role')

        user = User.objects.create(username='missed-auditor')
        system_auditor_role, _ = Role.objects.get_or_create(singleton_name='system_auditor', defaults={'role_field': 'system_auditor'})
        system_auditor_role.members.add(user)

        state = migrator.apply_tested_migration(('main', '0192_custom_roles'))
        RoleUserAssignment = state.apps.get_model('dab_rbac', 'RoleUserAssignment')
        RoleDefinition = state.apps.get_model('dab_rbac', 'RoleDefinition')

        # Simulate the pre-fix state: remove the Platform Auditor assignment
        platform_auditor = RoleDefinition.objects.get(name='Platform Auditor')
        RoleUserAssignment.objects.filter(user=user.id, role_definition=platform_auditor).delete()
        assert not RoleUserAssignment.objects.filter(user=user.id, role_definition=platform_auditor).exists(), (
            "Setup: user should not have Platform Auditor before corrective migration"
        )

        state = migrator.apply_tested_migration(('main', '0210_fix_system_auditor_migration'))
        RoleUserAssignment = state.apps.get_model('dab_rbac', 'RoleUserAssignment')

        assert RoleUserAssignment.objects.filter(user=user.id, role_definition__name='Platform Auditor').exists(), (
            "Corrective migration should have backfilled Platform Auditor"
        )

    def test_fix_system_auditor_migration_no_duplicates(self, migrator):
        """
        Migration 0210 must be idempotent — users who already have
        Platform Auditor should not receive a duplicate assignment.
        """
        state = migrator.apply_initial_migration(('main', '0190_alter_inventorysource_source_and_more'))
        User = state.apps.get_model('auth', 'User')
        Role = state.apps.get_model('main', 'Role')

        user = User.objects.create(username='already-auditor')
        system_auditor_role, _ = Role.objects.get_or_create(singleton_name='system_auditor', defaults={'role_field': 'system_auditor'})
        system_auditor_role.members.add(user)

        state = migrator.apply_tested_migration(('main', '0192_custom_roles'))
        RoleUserAssignment = state.apps.get_model('dab_rbac', 'RoleUserAssignment')

        # Confirm the user already has the assignment (from the fixed 0192)
        assert RoleUserAssignment.objects.filter(user=user.id, role_definition__name='Platform Auditor').exists()

        state = migrator.apply_tested_migration(('main', '0210_fix_system_auditor_migration'))
        RoleUserAssignment = state.apps.get_model('dab_rbac', 'RoleUserAssignment')

        assert RoleUserAssignment.objects.filter(user=user.id, role_definition__name='Platform Auditor').count() == 1, (
            "Should have exactly one Platform Auditor assignment, not duplicates"
        )


# NOT NULL columns of main_jobevent (plus the nullable job_id, which we always set so the
# unique index actually has something to compare). We insert via raw SQL rather than the
# historical ORM model so we can drive (job_id, job_created, counter) directly and stay
# identical across vendors; every other NOT NULL column just gets an inert default.
_JOBEVENT_COLUMNS = (
    'modified',
    'event',
    'event_data',
    'failed',
    'changed',
    'host_name',
    'play',
    'role',
    'task',
    'counter',
    'job_id',
    'uuid',
    'parent_uuid',
    'end_line',
    'playbook',
    'start_line',
    'stdout',
    'verbosity',
    'job_created',
)


def _insert_jobevent(cursor, *, job_id, job_created, counter):
    """Insert one main_jobevent row with the given (job_id, job_created, counter)."""
    values = [
        job_created,  # modified
        '',  # event
        '{}',  # event_data
        False,  # failed
        False,  # changed
        '',  # host_name
        '',  # play
        '',  # role
        '',  # task
        counter,  # counter
        job_id,  # job_id
        '',  # uuid
        '',  # parent_uuid
        0,  # end_line
        '',  # playbook
        0,  # start_line
        '',  # stdout
        0,  # verbosity
        job_created,  # job_created
    ]
    columns = ', '.join(f'"{c}"' for c in _JOBEVENT_COLUMNS)
    placeholders = ', '.join(['%s'] * len(_JOBEVENT_COLUMNS))
    cursor.execute(f'INSERT INTO main_jobevent ({columns}) VALUES ({placeholders})', values)


@pytest.mark.migration_test
@pytest.mark.django_db
class TestEventCounterUniqueIndex:
    """
    End-to-end test of migration 0215_event_counter_unique_index against the REAL migrated
    schema (i.e. under ``--migrations``, which the ``migration_test`` CI job uses -- our normal
    unit tests run with ``--nomigrations`` and never exercise this SQL).

    0215 is a SeparateDatabaseAndState migration that creates a UNIQUE index
    ``main_jobevent_counter_uniq`` on (job_id, job_created, counter). On PostgreSQL it is
    created ``ON ONLY`` the partitioned parent, so pre-existing partitions (which may hold
    duplicate rows) are left untouched and only partitions attached afterwards inherit the
    index. On SQLite there are no partitions, so a plain UNIQUE index is created on the table.
    """

    PARENT_INDEX = 'main_jobevent_counter_uniq'
    # distinct hours so the "pre-migration" and "post-migration" partitions never collide
    PRE_HOUR = datetime.datetime(2020, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)
    NEW_HOUR = datetime.datetime(2020, 6, 1, 0, 0, tzinfo=datetime.timezone.utc)

    def test_counter_unique_index(self, migrator):
        migrator.apply_initial_migration(('main', '0214_instance_departed_at'))
        if connection.vendor == 'postgresql':
            self._assert_postgresql(migrator)
        else:
            self._assert_other(migrator)

    # -- PostgreSQL -------------------------------------------------------------------------

    def _partition_name(self, hour):
        return 'main_jobevent_' + hour.strftime('%Y%m%d_%H')

    def _child_counter_index(self, cursor, partition):
        """Return the name of the counter_uniq child index attached to ``partition``, if any.

        A child index of the partitioned parent index is tracked in pg_inherits; we look for
        the one whose table (indrelid) is this partition.
        """
        cursor.execute(
            """
            SELECT child.relname
            FROM pg_inherits inh
            JOIN pg_class parent ON parent.oid = inh.inhparent
            JOIN pg_class child ON child.oid = inh.inhrelid
            JOIN pg_index idx ON idx.indexrelid = child.oid
            WHERE parent.relname = %s AND idx.indrelid = %s::regclass
            """,
            [self.PARENT_INDEX, partition],
        )
        row = cursor.fetchone()
        return row[0] if row else None

    def _assert_postgresql(self, migrator):
        from awx.main.utils.common import create_partition

        pre_partition = self._partition_name(self.PRE_HOUR)
        new_partition = self._partition_name(self.NEW_HOUR)
        try:
            # (a) A PRE-migration partition holding a duplicate (job_id, job_created, counter).
            create_partition('main_jobevent', start=self.PRE_HOUR)
            pre_created = self.PRE_HOUR + datetime.timedelta(minutes=30)
            with connection.cursor() as cursor:
                _insert_jobevent(cursor, job_id=1, job_created=pre_created, counter=7)
                _insert_jobevent(cursor, job_id=1, job_created=pre_created, counter=7)  # duplicate OK pre-0215

            # (b) Apply the tested migration.
            migrator.apply_tested_migration(('main', '0215_event_counter_unique_index'))

            with connection.cursor() as cursor:
                # (c) Parent has the ON ONLY unique index.
                cursor.execute(
                    "SELECT pg_get_indexdef(c.oid), i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = %s",
                    [self.PARENT_INDEX],
                )
                row = cursor.fetchone()
                assert row is not None, f'parent index {self.PARENT_INDEX} was not created'
                indexdef, indisvalid = row
                assert 'ON ONLY' in indexdef, f'expected ON ONLY form, got: {indexdef}'

                # (d) The pre-migration partition did NOT inherit the index and still holds the
                # duplicate rows -- the by-design gap the backfill command later fixes. The
                # parent index is therefore reported invalid.
                assert self._child_counter_index(cursor, pre_partition) is None, 'pre-migration partition should NOT have an attached counter_uniq index'
                assert indisvalid is False, 'parent index should be invalid while a partition lacks the child index'
                cursor.execute(f'SELECT count(*) FROM "{pre_partition}" WHERE job_id = 1 AND counter = 7')
                assert cursor.fetchone()[0] == 2, 'duplicate rows in the pre-migration partition should be untouched by 0215'

            # (e) A NEW partition attached after 0215 DOES inherit the unique index, and a
            # duplicate insert into it is rejected.
            create_partition('main_jobevent', start=self.NEW_HOUR)
            with connection.cursor() as cursor:
                assert self._child_counter_index(cursor, new_partition) is not None, 'partition attached after 0215 should have an attached counter_uniq index'
                new_created = self.NEW_HOUR + datetime.timedelta(minutes=30)
                _insert_jobevent(cursor, job_id=2, job_created=new_created, counter=9)
            with pytest.raises(IntegrityError):
                with connection.cursor() as cursor:
                    _insert_jobevent(cursor, job_id=2, job_created=new_created, counter=9)
        finally:
            # Leave the database pristine: drop the partitions we created (this also removes
            # their rows and child indexes and detaches them from the parent).
            with connection.cursor() as cursor:
                for partition in (pre_partition, new_partition):
                    cursor.execute(f'DROP TABLE IF EXISTS "{partition}"')

    # -- SQLite (and other non-partitioned backends) ----------------------------------------

    def _assert_other(self, migrator):
        migrator.apply_tested_migration(('main', '0215_event_counter_unique_index'))

        with connection.cursor() as cursor:
            # The plain UNIQUE index exists on the table itself (no partitions here).
            cursor.execute("PRAGMA index_list('main_jobevent')")
            # columns: seq, name, unique, origin, partial
            indexes = {row[1]: row[2] for row in cursor.fetchall()}
            assert self.PARENT_INDEX in indexes, f'{self.PARENT_INDEX} missing; have {list(indexes)}'
            assert indexes[self.PARENT_INDEX] == 1, f'{self.PARENT_INDEX} is not a UNIQUE index'

        # A duplicate (job_id, job_created, counter) must be rejected. main_jobevent still has
        # a FK to main_job on SQLite (partitioning dropped it only on PostgreSQL), and we are
        # exercising the counter index, not referential integrity -- so disable FK enforcement
        # for these inserts rather than materialize a full Job row.
        job_created = self.NEW_HOUR + datetime.timedelta(minutes=30)
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA foreign_keys=OFF')
        try:
            with connection.cursor() as cursor:
                _insert_jobevent(cursor, job_id=1, job_created=job_created, counter=7)
            with pytest.raises(IntegrityError):
                with connection.cursor() as cursor:
                    _insert_jobevent(cursor, job_id=1, job_created=job_created, counter=7)
        finally:
            with connection.cursor() as cursor:
                cursor.execute('DELETE FROM main_jobevent WHERE job_id = 1 AND counter = 7')
                cursor.execute('PRAGMA foreign_keys=ON')
