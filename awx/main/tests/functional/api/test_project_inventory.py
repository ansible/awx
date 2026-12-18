from pathlib import Path
from unittest.mock import patch

import pytest

from awx.api.versioning import reverse
from awx.main.models import Inventory, Job, JobHostSummary, Organization
from awx.main.tasks import host_map
from awx.main.tasks.jobs import RunJob

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_inventory(project):
    return Inventory.objects.create(
        name="Checkout inventory", organization=project.organization, kind="project", inventory_project=project, project_inventory_path="inventories/prod/hosts"
    )


@pytest.mark.parametrize('path', ['/etc/hosts', '../hosts', 'inventories/../../hosts', '', 'inventory//hosts'])
def test_invalid_project_path(post, admin_user, project, path):
    response = post(
        reverse('api:inventory_list'),
        dict(name='invalid', organization=project.organization_id, kind='project', inventory_project=project.pk, project_inventory_path=path),
        admin_user,
        expect=400,
    )
    assert 'project_inventory_path' in response.data


def test_inventory_admin_needs_project_use(post, user, project):
    operator = user('inventory-admin', False)
    project.organization.inventory_admin_role.members.add(operator)
    data = dict(name='from-git', organization=project.organization_id, kind='project', inventory_project=project.pk, project_inventory_path='inventory/hosts')
    post(reverse('api:inventory_list'), data, operator, expect=403)
    project.use_role.members.add(operator)
    created = post(reverse('api:inventory_list'), data, operator, expect=201)
    assert created.data['inventory_project'] == project.pk


def test_organization_boundary(post, admin_user, project):
    other = Organization.objects.create(name='Other')
    r = post(
        reverse('api:inventory_list'),
        dict(name='wrong org', organization=other.pk, kind='project', inventory_project=project.pk, project_inventory_path='hosts'),
        admin_user,
        expect=400,
    )
    assert 'inventory_project' in r.data


@pytest.mark.parametrize(
    'url,params',
    [('api:host_list', {'name': 'static'}), ('api:group_list', {'name': 'static'}), ('api:inventory_source_list', {'name': 'shared', 'source': 'scm'})],
)
def test_shared_inventory_writes_are_rejected(post, admin_user, project_inventory, url, params):
    r = post(reverse(url), dict(inventory=project_inventory.pk, **params), admin_user, expect=400)
    assert 'inventory' in r.data


def test_launch_prompts_preserve_project_ownership(project, project_inventory, job_template):
    job_template.inventory = project_inventory
    job_template.project = project
    job_template.ask_scm_branch_on_launch = True
    _, _, errors = job_template._accept_or_ignore_job_kwargs(scm_branch='another')
    assert 'scm_branch' in errors
    project.allow_override = True
    project.save(update_fields=['allow_override'])
    accepted, _, errors = job_template._accept_or_ignore_job_kwargs(scm_branch='green')
    assert not errors and accepted['scm_branch'] == 'green'
    job_template.project = None
    _, _, errors = job_template._accept_or_ignore_job_kwargs(scm_branch=None)
    assert 'inventory' in errors


def test_job_private_inventory_and_recovery(project, project_inventory, tmp_path):
    job = Job.objects.create(inventory=project_inventory, project=project)
    files = []
    for color in ('blue', 'green'):
        private = tmp_path / color
        (private / 'inventory').mkdir(parents=True)
        source = private / 'project' / 'inventories' / 'prod'
        (source / 'host_vars').mkdir(parents=True)
        (source / 'hosts').write_text(color)
        (source / 'host_vars' / f'{color}.yml').write_text('remote_tower_id: 999')
        task = RunJob()
        files.append(task.build_inventory(job, str(private)))
        assert task.runner_callback.host_map == {}
        assert (private / 'inventory' / 'host_vars' / f'{color}.yml').read_text() == 'remote_tower_id: 999'
    assert [Path(f).read_text() for f in files] == ['blue', 'green']
    assert host_map.read_host_map(job) == {}
    JobHostSummary.objects.create(job=job, host_name='green', failures=1)
    assert list(job.retry_qs('failed').values_list('name', flat=True)) == ['green']
    assert not project_inventory.hosts.exists()


def test_checkout_boundaries(project, project_inventory, tmp_path):
    job = Job(inventory=project_inventory, project=project)
    (tmp_path / 'inventory').mkdir()
    src = tmp_path / 'project' / 'inventories' / 'prod'
    src.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.write_text('do not copy')
    (src / 'hosts').symlink_to(outside)
    with pytest.raises(RuntimeError, match='outside'):
        RunJob().build_inventory(job, str(tmp_path))
    (src / 'hosts').unlink()
    (src / 'hosts').write_text('green')
    (src / 'group_vars').mkdir()
    (src / 'group_vars' / 'all.yml').symlink_to(outside)
    with pytest.raises(RuntimeError, match='regular files'):
        RunJob().build_inventory(job, str(tmp_path))


def test_ordinary_inventory_uses_existing_rendering(inventory, project, tmp_path):
    job = Job(inventory=inventory, project=project)
    with patch.object(RunJob, 'write_inventory_file', return_value='ordinary') as render:
        assert RunJob().build_inventory(job, str(tmp_path)) == 'ordinary'
    assert render.call_args.args[0] == inventory
