from pathlib import Path
from unittest import mock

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


def test_project_inventory_creation_options(options, admin_user):
    fields = options(reverse('api:inventory_list'), admin_user).data['actions']['POST']
    assert 'inventory_project' in fields and 'project_inventory_path' in fields
    assert 'scm_branch' not in fields


def test_inventory_admin_needs_project_use(post, user, project):
    operator = user('inventory-admin', False)
    project.organization.inventory_admin_role.members.add(operator)
    data = dict(name='from-git', organization=project.organization_id, kind='project', inventory_project=project.pk, project_inventory_path='inventory/hosts')
    post(reverse('api:inventory_list'), data, operator, expect=403)
    project.use_role.members.add(operator)
    created = post(reverse('api:inventory_list'), data, operator, expect=201)
    assert created.data['inventory_project'] == project.pk
    assert created.data['summary_fields']['inventory_project'] == {'id': project.pk, 'name': project.name}


def test_inventory_path_change_requires_project_use(patch, user, project_inventory):
    operator = user('inventory-admin', False)
    project_inventory.admin_role.members.add(operator)
    url = reverse('api:inventory_detail', kwargs={'pk': project_inventory.pk})
    patch(url, {'description': 'updated'}, operator, expect=200)
    data = {'project_inventory_path': 'inventories/test/hosts'}
    patch(url, data, operator, expect=403)
    project_inventory.inventory_project.use_role.members.add(operator)
    updated = patch(url, data, operator, expect=200)
    assert updated.data['project_inventory_path'] == data['project_inventory_path']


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


@pytest.mark.parametrize(
    'filename,plugins,staged_name',
    [('hosts', 'yaml,ini', 'hosts'), ('hosts.ini', 'ini', 'hosts'), ('hosts.YML', 'yaml', 'hosts.yml'), ('hosts.json', 'yaml', 'hosts.yml')],
)
def test_project_inventory_formats(project, project_inventory, execution_environment, tmp_path, filename, plugins, staged_name):
    project_inventory.project_inventory_path = f'inventories/prod/{filename}'
    job = Job.objects.create(inventory=project_inventory, project=project, execution_environment=execution_environment)
    task = RunJob()
    task.instance = job
    source = tmp_path / 'project' / project_inventory.project_inventory_path
    source.parent.mkdir(parents=True)
    source.write_text('blue' if plugins == 'ini' else '{"all": {"hosts": {"blue": {}}}}')
    (tmp_path / 'inventory').mkdir()
    env = task.build_env(job, str(tmp_path))
    assert env['ANSIBLE_INVENTORY_ENABLED'] == plugins
    assert env['ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED'] == 'True'
    staged = Path(task.build_inventory(job, str(tmp_path)))
    assert staged == tmp_path / 'inventory' / staged_name
    assert staged.read_bytes() == source.read_bytes()


def test_one_launch_branch_selects_playbook_and_inventory(project, project_inventory, job_template, tmp_path):
    project.allow_override = True
    project.save(update_fields=['allow_override'])
    job_template.project = project
    job_template.inventory = project_inventory
    job_template.ask_scm_branch_on_launch = True
    job_template.playbook = 'deploy.yml'
    job_template.save()

    def checkout(selected_project, private_data_dir, scm_branch):
        assert selected_project == project
        root = Path(private_data_dir, 'project')
        source = root / project_inventory.project_inventory_path
        source.parent.mkdir(parents=True)
        source.write_text(f'all:\n  hosts:\n    {scm_branch}:\n')
        (root / 'deploy.yml').write_text(f'- hosts: {scm_branch}\n')

    staged = {}
    for branch in ('blue', 'green'):
        accepted, _, errors = job_template._accept_or_ignore_job_kwargs(scm_branch=branch)
        assert not errors
        job = job_template.create_unified_job(**accepted)
        private = tmp_path / str(job.pk)
        (private / 'inventory').mkdir(parents=True)
        task = RunJob()
        with mock.patch.object(task, 'sync_and_copy', side_effect=checkout) as sync:
            task.build_project_dir(job, str(private))
            staged[branch] = Path(task.build_inventory(job, str(private)))
            sync.assert_called_once_with(project, str(private), scm_branch=branch)
        assert (private / 'project' / job.playbook).read_text() == f'- hosts: {branch}\n'

    for branch, path in staged.items():
        assert path.read_text() == f'all:\n  hosts:\n    {branch}:\n'
    assert not project_inventory.inventory_sources.exists()
    assert not project_inventory.hosts.exists()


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
    with mock.patch.object(RunJob, 'write_inventory_file', return_value='ordinary') as render:
        assert RunJob().build_inventory(job, str(tmp_path)) == 'ordinary'
    assert render.call_args.args[0] == inventory
