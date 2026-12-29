from __future__ import absolute_import, division, print_function

__metaclass__ = type

import json
from unittest import mock

import pytest

from awx.api.serializers import UserSerializer
from awx.main.models import Credential, Inventory, JobTemplate, Label, NotificationTemplate, Organization, User

HIDDEN = 'VALUE_SPECIFIED_IN_NO_LOG_PARAMETER'


@pytest.fixture
def run_diff(run_module, admin_user):
    """Run a module in diff mode and return the result, by default also in check mode."""

    def rf(module_name, check_mode=True, **module_args):
        result = run_module(module_name, dict(module_args, _ansible_diff=True, _ansible_check_mode=check_mode), admin_user)
        assert not result.get('failed', False), result.get('msg', result)
        return result

    return rf


@pytest.mark.django_db
@pytest.mark.parametrize('check_mode', [True, False])
def test_diff_create(run_diff, check_mode):
    result = run_diff('organization', check_mode=check_mode, name='foo', description='bar')

    assert result['changed']
    assert result['diff'] == [
        {
            'before_header': 'organization foo',
            'after_header': 'organization foo',
            'before': {},
            'after': {'name': 'foo', 'description': 'bar'},
        }
    ]
    assert Organization.objects.filter(name='foo').exists() is not check_mode


@pytest.mark.django_db
@pytest.mark.parametrize('check_mode', [True, False])
def test_diff_update_only_shows_changed_fields(run_diff, organization, check_mode):
    result = run_diff('organization', check_mode=check_mode, name=organization.name, description='new', max_hosts=0)

    assert result['changed']
    assert len(result['diff']) == 1
    assert result['diff'][0]['before'] == {'description': ''}
    assert result['diff'][0]['after'] == {'description': 'new'}
    organization.refresh_from_db()
    assert organization.description == ('' if check_mode else 'new')


@pytest.mark.django_db
@pytest.mark.parametrize('check_mode', [True, False])
def test_diff_delete(run_diff, organization, check_mode):
    result = run_diff('organization', check_mode=check_mode, name=organization.name, state='absent')

    assert result['changed']
    assert len(result['diff']) == 1
    before = result['diff'][0]['before']
    assert before['name'] == organization.name
    assert 'related' not in before
    assert 'summary_fields' not in before
    assert result['diff'][0]['after'] == {}
    assert Organization.objects.filter(name=organization.name).exists() is check_mode


@pytest.mark.django_db
def test_no_diff_without_change(run_diff, organization):
    result = run_diff('organization', name=organization.name, description=organization.description)

    assert not result['changed']
    assert 'diff' not in result


@pytest.mark.django_db
def test_no_diff_if_not_requested(run_module, admin_user):
    result = run_module('organization', dict(name='foo'), admin_user)

    assert result['changed']
    assert 'diff' not in result


@pytest.mark.django_db
@pytest.mark.parametrize('check_mode', [True, False])
def test_diff_associations(run_diff, job_template, organization, check_mode):
    old, new = (Label.objects.create(name=name, organization=organization) for name in ('old', 'new'))
    job_template.labels.add(old)

    result = run_diff('job_template', check_mode=check_mode, name=job_template.name, description='changed', labels=['new'])

    assert result['changed']
    assert len(result['diff']) == 1
    assert result['diff'][0]['before'] == {'description': '', 'labels': ['old (id {0})'.format(old.id)]}
    assert result['diff'][0]['after'] == {'description': 'changed', 'labels': ['new (id {0})'.format(new.id)]}

    result = run_diff('job_template', check_mode=True, name=job_template.name, labels=['old' if check_mode else 'new'])
    assert not result['changed']
    assert 'diff' not in result


@pytest.mark.django_db
def test_diff_related_names(run_diff, job_template, inventory, organization):
    new_inventory = Inventory.objects.create(name='new-inv', organization=organization)
    old, new = ('{0} (id {1})'.format(inv.name, inv.id) for inv in (inventory, new_inventory))

    result = run_diff('job_template', name=job_template.name, inventory='new-inv')
    assert result['diff'][0]['before'] == {'inventory': old}
    assert result['diff'][0]['after'] == {'inventory': new}

    result = run_diff('job_template', name=job_template.name, state='absent')
    assert result['diff'][0]['before']['inventory'] == old
    # The id of the object itself stays as it is
    assert result['diff'][0]['before']['id'] == job_template.id


@pytest.mark.django_db
def test_diff_unknown_name(collection_import):
    """An object without a known name is shown by its id, also if an object of another type has the same id."""
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    module = ControllerAPIModule(argument_spec={}, direct_params={})
    module._remember_name('projects', {'id': 1, 'name': 'foo'})

    assert module._show_names({'project': 1, 'inventory': 1, 'credentials': [1], 'timeout': 1}) == {
        'project': 'foo (id 1)',
        'inventory': 1,
        'credentials': [1],
        'timeout': 1,
    }


@pytest.mark.django_db
def test_diff_create_with_associations(run_diff, project, inventory, organization):
    label = Label.objects.create(name='foo', organization=organization)

    result = run_diff('job_template', name='new-jt', playbook='helloworld.yml', project=project.name, inventory=inventory.name, labels=['foo'])

    assert result['diff'][0]['after']['labels'] == ['foo (id {0})'.format(label.id)]
    assert not JobTemplate.objects.filter(name='new-jt').exists()


@pytest.mark.django_db
@pytest.mark.parametrize('check_mode', [True, False])
@pytest.mark.parametrize('returned_by_api', [True, False])
def test_diff_user_password(run_diff, check_mode, returned_by_api):
    """Not every server returns a placeholder for the password, the module must not depend on it."""
    User.objects.create(username='Bob')
    to_representation = UserSerializer.to_representation

    def without_password(self, obj):
        ret = to_representation(self, obj)
        ret.pop('password', None)
        return ret

    with mock.patch('awx.api.serializers.update_session_auth_hash'):
        with mock.patch.object(UserSerializer, 'to_representation', new=to_representation if returned_by_api else without_password):
            result = run_diff('user', check_mode=check_mode, username='Bob', password='pass4word')

    assert result['changed']
    assert result['diff'][0]['before'] == ({'password': '$encrypted$'} if returned_by_api else {})
    assert result['diff'][0]['after'] == {'password': HIDDEN}
    assert 'pass4word' not in json.dumps(result['diff'])


@pytest.mark.django_db
def test_diff_credential_secrets(run_diff, machine_credential, organization):
    machine_credential.organization = organization
    machine_credential.save()

    result = run_diff(
        'credential',
        name=machine_credential.name,
        organization=organization.name,
        credential_type='Machine',
        inputs={'username': 'test_user', 'password': 'n3w-s3cret'},
    )

    assert Credential.objects.count() == 1
    assert result['diff'][0]['before']['inputs']['password'] == '$encrypted$'
    assert result['diff'][0]['after']['inputs']['password'] == HIDDEN
    assert 'n3w-s3cret' not in json.dumps(result['diff'])


@pytest.mark.django_db
def test_diff_notification_secrets(run_diff, organization):
    module_args = dict(
        name='foo',
        organization=organization.name,
        notification_type='slack',
        notification_configuration={'token': 's3cret-token', 'channels': ['general']},
    )

    for check_mode in (True, False):
        result = run_diff('notification_template', check_mode=check_mode, **module_args)
        assert result['diff'][0]['after']['notification_configuration'] == {'token': HIDDEN, 'channels': ['general']}

    module_args['notification_configuration'] = {'token': 'n3w-s3cret', 'channels': ['random']}
    result = run_diff('notification_template', **module_args)
    assert result['diff'][0]['before'] == {'notification_configuration': {'token': '$encrypted$', 'channels': ['general']}}
    assert result['diff'][0]['after'] == {'notification_configuration': {'token': HIDDEN, 'channels': ['random']}}


def test_notification_secrets_are_complete(collection_import):
    """Fails if a notification type adds a password field that diff mode would not hide."""
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    secrets = {
        field
        for backend in NotificationTemplate.CLASS_FOR_NOTIFICATION_TYPE.values()
        for field, options in backend.init_parameters.items()
        if options['type'] == 'password'
    }
    assert secrets == set(ControllerAPIModule.NOTIFICATION_SECRETS)


@pytest.mark.django_db
def test_diff_host_config_key(run_diff, job_template):
    job_template.host_config_key = 'old-s3cret'
    job_template.save()

    result = run_diff('job_template', name=job_template.name, host_config_key='n3w-s3cret')

    assert result['diff'][0]['before'] == {'host_config_key': '$encrypted$'}
    assert result['diff'][0]['after'] == {'host_config_key': HIDDEN}


@pytest.mark.django_db
@pytest.mark.parametrize('module_name', ['job_template', 'workflow_job_template'])
def test_diff_survey_spec(run_diff, request, survey_spec, module_name):
    template = request.getfixturevalue(module_name)
    survey_spec['spec'].append(
        {'index': 1, 'question_name': 'secret?', 'default': 's3cret-default', 'variable': 'secret', 'type': 'password', 'required': False}
    )

    result = run_diff(module_name, name=template.name, survey_spec=survey_spec)

    assert result['changed']
    assert result['diff'][0]['before_header'] == 'survey_spec of {0}'.format(template.name)
    assert result['diff'][0]['before'] == {}
    assert result['diff'][0]['after']['spec'][0]['default'] == 'mydef'
    assert result['diff'][0]['after']['spec'][1]['default'] == HIDDEN


@pytest.mark.django_db
@pytest.mark.parametrize('check_mode', [True, False])
@pytest.mark.parametrize('state', ['present', 'absent'])
def test_diff_role(run_diff, organization, inventory, check_mode, state):
    """All grants are in the diff, also in check mode where the module exits on the first one."""
    member, rando = (User.objects.create(username=name) for name in ('member', 'rando'))
    for role in (organization.admin_role, inventory.admin_role):
        role.members.add(member)
        if state == 'absent':
            role.members.add(rando)

    module_args = dict(role='admin', users=['rando'], organizations=[organization.name], inventories=[inventory.name], state=state)
    result = run_diff('role', check_mode=check_mode, **module_args)

    without = {'users': ['member (id {0})'.format(member.id)]}
    granted = {'users': without['users'] + ['rando (id {0})'.format(rando.id)]}
    assert result['changed']
    assert {diff['before_header'] for diff in result['diff']} == {
        'admin role of organization {0}'.format(organization.name),
        'admin role of inventory {0}'.format(inventory.name),
    }
    for diff in result['diff']:
        assert diff['before'] == (without if state == 'present' else granted)
        assert diff['after'] == (granted if state == 'present' else without)
    for role in (organization.admin_role, inventory.admin_role):
        assert role.members.filter(pk=rando.pk).exists() is ((state == 'present') is not check_mode)

    if not check_mode:
        result = run_diff('role', **module_args)
        assert not result['changed']
        assert 'diff' not in result


@pytest.mark.django_db
def test_diff_role_team(run_diff, inventory, team):
    result = run_diff('role', role='use', team=team.name, inventory=inventory.name)

    assert len(result['diff']) == 1
    assert result['diff'][0]['before'] == {'teams': []}
    assert result['diff'][0]['after'] == {'teams': ['{0} (id {1})'.format(team.name, team.id)]}


@pytest.mark.django_db
def test_diff_copy(run_diff, job_template):
    result = run_diff('job_template', name='the-copy', copy_from=job_template.name)

    assert result['changed']
    assert result['diff'][0]['after'] == {'name': 'the-copy', 'copy_from': job_template.name}
