import logging

from django.db import migrations

logger = logging.getLogger('awx.main.migrations')

ROLE_NAMES = (
    'Organization Project Admin',
    'Organization Credential Admin',
    'Organization Inventory Admin',
    'Organization JobTemplate Admin',
    'Organization NotificationTemplate Admin',
    'Organization WorkflowJobTemplate Admin',
    'Organization ExecutionEnvironment Admin',
)

def strip_leftover_member_organization(apps, schema_editor):
    Permission = apps.get_model('dab_rbac', 'DABPermission')
    RoleDefinition = apps.get_model('dab_rbac', 'RoleDefinition')
    member = Permission.objects.filter(codename='member_organization').first()
    if member is None:
        return
    changed = []
    for role_definition in RoleDefinition.objects.filter(managed=True, name__in=ROLE_NAMES):
        if role_definition.permissions.filter(pk=member.pk).exists():
            role_definition.permissions.remove(member)
            changed.append(role_definition.pk)
            logger.info('Removed member_organization from %s', role_definition.name)
    if changed:
        from ansible_base.rbac.caching import recompute_role_evaluations
        from ansible_base.rbac.models import ObjectRole

        object_roles = ObjectRole.objects.filter(role_definition_id__in=changed)
        recompute_role_evaluations(object_roles)
  


class Migration(migrations.Migration):
    dependencies = [
        ('main', '0215_event_counter_unique_index'),
    ]

    operations = [
        migrations.RunPython(strip_leftover_member_organization, migrations.RunPython.noop),
    ]
