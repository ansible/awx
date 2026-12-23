import pytest

from awx.main.access import InstanceGroupAccess, JobTemplateAccess, NotificationTemplateAccess, WorkflowJobTemplateAccess
from awx.main.models.credential import Credential, CredentialType
from awx.main.models.organization import Organization

from ansible_base.rbac.models import RoleDefinition


@pytest.mark.django_db
def test_instance_group_object_role_delete(rando, instance_group, setup_managed_roles):
    """Basic functionality of IG object-level admin role function AAP-25506"""
    rd = RoleDefinition.objects.get(name='InstanceGroup Admin')
    rd.give_permission(rando, instance_group)
    access = InstanceGroupAccess(rando)
    assert access.can_delete(instance_group)


@pytest.mark.django_db
def test_notification_template_object_role_change(rando, notification_template, setup_managed_roles):
    """Basic functionality of NT object-level admin role function AAP-25493"""
    rd = RoleDefinition.objects.get(name='NotificationTemplate Admin')
    rd.give_permission(rando, notification_template)
    access = NotificationTemplateAccess(rando)
    assert access.can_change(notification_template, {'name': 'new name'})


@pytest.mark.django_db
def test_organization_auditor_role(rando, setup_managed_roles, organization, inventory, project, jt_linked):
    obj_list = (inventory, project, jt_linked)
    for obj in obj_list:
        assert obj.organization == organization, obj  # sanity

    assert [rando.has_obj_perm(obj, 'view') for obj in obj_list] == [False for i in range(3)], obj_list

    rd = RoleDefinition.objects.get(name='Organization Audit')
    rd.give_permission(rando, organization)

    codename_set = set(rd.permissions.values_list('codename', flat=True))
    assert not ({'view_inventory', 'view_jobtemplate', 'audit_organization'} - codename_set)  # sanity

    assert [obj in type(obj).access_qs(rando) for obj in obj_list] == [True for i in range(3)], obj_list
    assert [rando.has_obj_perm(obj, 'view') for obj in obj_list] == [True for i in range(3)], obj_list


@pytest.mark.django_db
def test_jt_admin_cannot_set_cross_org_webhook_credential(rando, jt_linked, setup_managed_roles):
    """JT admin must have use_role on webhook_credential to set it."""
    other_org = Organization.objects.create(name='other-org')
    github_ct = CredentialType.defaults['github_token']()
    github_ct.save()
    other_cred = Credential.objects.create(
        credential_type=github_ct,
        name='other-org-github-token',
        organization=other_org,
        inputs={'token': 'secret'},
    )

    rd = RoleDefinition.objects.get(name='JobTemplate Admin')
    rd.give_permission(rando, jt_linked)
    jt_linked.inventory.use_role.members.add(rando)
    jt_linked.project.use_role.members.add(rando)

    access = JobTemplateAccess(rando)
    assert not access.can_change(jt_linked, {'webhook_credential': other_cred.pk})


@pytest.mark.django_db
def test_jt_admin_can_set_own_webhook_credential(rando, jt_linked, setup_managed_roles):
    """JT admin with use_role on a credential can set it as webhook_credential."""
    github_ct = CredentialType.defaults['github_token']()
    github_ct.save()
    own_cred = Credential.objects.create(
        credential_type=github_ct,
        name='own-github-token',
        organization=jt_linked.organization,
        inputs={'token': 'secret'},
    )
    own_cred.use_role.members.add(rando)
    jt_linked.inventory.use_role.members.add(rando)
    jt_linked.project.use_role.members.add(rando)

    rd = RoleDefinition.objects.get(name='JobTemplate Admin')
    rd.give_permission(rando, jt_linked)

    access = JobTemplateAccess(rando)
    assert access.can_change(jt_linked, {'webhook_credential': own_cred.pk})


@pytest.mark.django_db
def test_wfjt_admin_cannot_set_cross_org_webhook_credential(rando, workflow_job_template, setup_managed_roles):
    """WFJT admin must have use_role on webhook_credential to set it."""
    other_org = Organization.objects.create(name='other-org')
    github_ct = CredentialType.defaults['github_token']()
    github_ct.save()
    other_cred = Credential.objects.create(
        credential_type=github_ct,
        name='other-org-github-token',
        organization=other_org,
        inputs={'token': 'secret'},
    )

    rd = RoleDefinition.objects.get(name='WorkflowJobTemplate Admin')
    rd.give_permission(rando, workflow_job_template)

    access = WorkflowJobTemplateAccess(rando)
    assert not access.can_change(workflow_job_template, {'webhook_credential': other_cred.pk})


@pytest.mark.django_db
def test_wfjt_admin_can_set_own_webhook_credential(rando, workflow_job_template, setup_managed_roles):
    """WFJT admin with use_role on a credential can set it as webhook_credential."""
    github_ct = CredentialType.defaults['github_token']()
    github_ct.save()
    own_cred = Credential.objects.create(
        credential_type=github_ct,
        name='own-github-token',
        organization=workflow_job_template.organization,
        inputs={'token': 'secret'},
    )
    own_cred.use_role.members.add(rando)

    rd = RoleDefinition.objects.get(name='WorkflowJobTemplate Admin')
    rd.give_permission(rando, workflow_job_template)

    access = WorkflowJobTemplateAccess(rando)
    assert access.can_change(workflow_job_template, {'webhook_credential': own_cred.pk})


@pytest.mark.django_db
def test_ig_admin_cannot_set_cross_org_credential(rando, instance_group, kube_credential, setup_managed_roles):
    """IG admin must have use_role on credential to set it on the instance group."""
    rd = RoleDefinition.objects.get(name='InstanceGroup Admin')
    rd.give_permission(rando, instance_group)

    access = InstanceGroupAccess(rando)
    assert not access.can_change(instance_group, {'credential': kube_credential.pk})


@pytest.mark.django_db
def test_ig_admin_can_set_credential_with_use_role(rando, instance_group, kube_credential, setup_managed_roles):
    """IG admin with use_role on a kube credential can set it on the instance group."""
    rd = RoleDefinition.objects.get(name='InstanceGroup Admin')
    rd.give_permission(rando, instance_group)
    kube_credential.use_role.members.add(rando)

    access = InstanceGroupAccess(rando)
    assert access.can_change(instance_group, {'credential': kube_credential.pk})
