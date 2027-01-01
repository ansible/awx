from __future__ import absolute_import, division, print_function

__metaclass__ = type

import json
import sys
from http.client import IncompleteRead
from io import BytesIO
from urllib.error import HTTPError

import pytest

from ansible.module_utils import basic
from ansible.module_utils.common.text.converters import to_bytes

from awx.main.models import Organization, Team, Project, Inventory
from requests.models import Response
from unittest import mock

awx_name = 'AWX'
controller_name = 'Red Hat Ansible Automation Platform'
ping_version = '1.2.3'


def getTowerheader(self, header_name, default):
    mock_headers = {'X-API-Product-Name': controller_name, 'X-API-Product-Version': ping_version}
    return mock_headers.get(header_name, default)


def getAWXheader(self, header_name, default):
    mock_headers = {'X-API-Product-Name': awx_name, 'X-API-Product-Version': ping_version}
    return mock_headers.get(header_name, default)


def getNoheader(self, header_name, default):
    mock_headers = {}
    return mock_headers.get(header_name, default)


def read(self):
    return json.dumps({})


def status(self):
    return 200


def mock_controller_ping_response(self, method, url, **kwargs):
    r = Response()
    r.getheader = getTowerheader.__get__(r)
    r.read = read.__get__(r)
    r.status = status.__get__(r)
    return r


def mock_awx_ping_response(self, method, url, **kwargs):
    r = Response()
    r.getheader = getAWXheader.__get__(r)
    r.read = read.__get__(r)
    r.status = status.__get__(r)
    return r


def mock_no_ping_response(self, method, url, **kwargs):
    r = Response()
    r.getheader = getNoheader.__get__(r)
    r.read = read.__get__(r)
    r.status = status.__get__(r)
    return r


def test_version_warning(collection_import, silence_warning):
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    cli_data = {'ANSIBLE_MODULE_ARGS': {}}
    testargs = ['module_file2.py', json.dumps(cli_data)]
    with mock.patch.object(sys, 'argv', testargs):
        with mock.patch('ansible.module_utils.urls.Request.open', new=mock_awx_ping_response):
            my_module = ControllerAPIModule(argument_spec=dict())
            my_module._COLLECTION_VERSION = "2.0.0"
            my_module._COLLECTION_TYPE = "awx"
            my_module.get_endpoint('ping')
    silence_warning.assert_called_once_with(
        'You are running collection version {0} but connecting to {1} version {2}'.format(my_module._COLLECTION_VERSION, awx_name, ping_version)
    )


def test_version_warning_strictness_awx(collection_import, silence_warning):
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    cli_data = {'ANSIBLE_MODULE_ARGS': {}}
    testargs = ['module_file2.py', json.dumps(cli_data)]
    # Compare 1.0.0 to 1.2.3 (major matches)
    with mock.patch.object(sys, 'argv', testargs):
        with mock.patch('ansible.module_utils.urls.Request.open', new=mock_awx_ping_response):
            my_module = ControllerAPIModule(argument_spec=dict())
            my_module._COLLECTION_VERSION = "1.0.0"
            my_module._COLLECTION_TYPE = "awx"
            my_module.get_endpoint('ping')
    silence_warning.assert_not_called()

    # Compare 1.2.0 to 1.2.3 (major matches minor does not count)
    with mock.patch.object(sys, 'argv', testargs):
        with mock.patch('ansible.module_utils.urls.Request.open', new=mock_awx_ping_response):
            my_module = ControllerAPIModule(argument_spec=dict())
            my_module._COLLECTION_VERSION = "1.2.0"
            my_module._COLLECTION_TYPE = "awx"
            my_module.get_endpoint('ping')
    silence_warning.assert_not_called()


def test_version_warning_strictness_controller(collection_import, silence_warning):
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    cli_data = {'ANSIBLE_MODULE_ARGS': {}}
    testargs = ['module_file2.py', json.dumps(cli_data)]
    # Compare 1.2.0 to 1.2.3 (major/minor matches)
    with mock.patch.object(sys, 'argv', testargs):
        with mock.patch('ansible.module_utils.urls.Request.open', new=mock_controller_ping_response):
            my_module = ControllerAPIModule(argument_spec=dict())
            my_module._COLLECTION_VERSION = "1.2.0"
            my_module._COLLECTION_TYPE = "controller"
            my_module.get_endpoint('ping')
    silence_warning.assert_not_called()

    # Compare 1.0.0 to 1.2.3 (major/minor fail to match)
    with mock.patch.object(sys, 'argv', testargs):
        with mock.patch('ansible.module_utils.urls.Request.open', new=mock_controller_ping_response):
            my_module = ControllerAPIModule(argument_spec=dict())
            my_module._COLLECTION_VERSION = "1.0.0"
            my_module._COLLECTION_TYPE = "controller"
            my_module.get_endpoint('ping')
    silence_warning.assert_called_once_with(
        'You are running collection version {0} but connecting to {1} version {2}'.format(my_module._COLLECTION_VERSION, controller_name, ping_version)
    )


def test_type_warning(collection_import, silence_warning):
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    cli_data = {'ANSIBLE_MODULE_ARGS': {}}
    testargs = ['module_file2.py', json.dumps(cli_data)]
    with mock.patch.object(sys, 'argv', testargs):
        with mock.patch('ansible.module_utils.urls.Request.open', new=mock_awx_ping_response):
            my_module = ControllerAPIModule(argument_spec={})
            my_module._COLLECTION_VERSION = ping_version
            my_module._COLLECTION_TYPE = "controller"
            my_module.get_endpoint('ping')
    silence_warning.assert_called_once_with(
        'You are using the {0} version of this collection but connecting to {1}'.format(my_module._COLLECTION_TYPE, awx_name)
    )


def test_duplicate_config(collection_import, silence_warning):
    # imports done here because of PATH issues unique to this test suite
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    data = {'name': 'zigzoom', 'zig': 'zoom', 'controller_username': 'bob', 'controller_config_file': 'my_config'}

    with mock.patch.object(ControllerAPIModule, 'load_config') as mock_load:
        argument_spec = dict(
            name=dict(required=True),
            zig=dict(type='str'),
        )
        ControllerAPIModule(argument_spec=argument_spec, direct_params=data)
        assert mock_load.mock_calls[-1] == mock.call('my_config')

    silence_warning.assert_called_once_with(
        'The parameter(s) controller_username were provided at the same time as '
        'controller_config_file. Precedence may be unstable, '
        'we suggest either using config file or params.'
    )


def test_no_templated_values(collection_import):
    """This test corresponds to replacements done by
    awx_collection/tools/roles/template_galaxy/tasks/main.yml
    Those replacements should happen at build time, so they should not be
    checked into source.
    """
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    assert ControllerAPIModule._COLLECTION_VERSION == "0.0.1-devel", (
        'The collection version is templated when the collection is built ' 'and the code should retain the placeholder of "0.0.1-devel".'
    )
    InventoryModule = collection_import('plugins.inventory.controller').InventoryModule
    assert InventoryModule.NAME == 'awx.awx.controller', (
        'The inventory plugin FQCN is templated when the collection is built ' 'and the code should retain the default of awx.awx.'
    )


def test_conflicting_name_and_id(run_module, admin_user):
    """In the event that 2 related items match our search criteria in this way:
    one item has an id that matches input
    one item has a name that matches input
    We should preference the id over the name.
    Otherwise, the universality of the controller_api lookup plugin is compromised.
    """
    org_by_id = Organization.objects.create(name='foo')
    slug = str(org_by_id.id)
    Organization.objects.create(name=slug)
    result = run_module('team', {'name': 'foo_team', 'description': 'fooin around', 'organization': slug}, admin_user)
    assert not result.get('failed', False), result.get('msg', result)
    team = Team.objects.filter(name='foo_team').first()
    assert str(team.organization_id) == slug, 'Lookup by id should be preferenced over name in cases of conflict.'
    assert team.organization.name == 'foo'


def test_multiple_lookup(run_module, admin_user):
    org1 = Organization.objects.create(name='foo')
    org2 = Organization.objects.create(name='bar')
    inv = Inventory.objects.create(name='Foo Inv')
    proj1 = Project.objects.create(
        name='foo',
        organization=org1,
        scm_type='git',
        scm_url="https://github.com/ansible/ansible-tower-samples",
    )
    Project.objects.create(
        name='foo',
        organization=org2,
        scm_type='git',
        scm_url="https://github.com/ansible/ansible-tower-samples",
    )
    result = run_module('job_template', {'name': 'Demo Job Template', 'project': proj1.name, 'inventory': inv.id, 'playbook': 'hello_world.yml'}, admin_user)
    assert result.get('failed', False)
    assert 'projects' in result['msg']
    assert 'foo' in result['msg']
    assert 'returned 2 items, expected 1' in result['msg']
    assert 'query' in result


def make_controller_module(collection_import, module_args=None, error_callback=None):
    ControllerAPIModule = collection_import('plugins.module_utils.controller_api').ControllerAPIModule
    cli_data = {'ANSIBLE_MODULE_ARGS': {'aap_token': 'test-token'} if module_args is None else module_args}
    with mock.patch.object(basic, '_ANSIBLE_ARGS', to_bytes(json.dumps(cli_data))):
        if hasattr(basic, '_ANSIBLE_PROFILE'):
            with mock.patch.object(basic, '_ANSIBLE_PROFILE', 'legacy'):
                return ControllerAPIModule(argument_spec=dict(), error_callback=error_callback)
        return ControllerAPIModule(argument_spec=dict(), error_callback=error_callback)


def make_http_error_opener(status_code, body):
    def opener(self, method, url, **kwargs):
        raise HTTPError(url, status_code, 'error', {}, BytesIO(body))

    return opener


def failing_request_payload(collection_import, status_code, body, method='GET', endpoint='projects', module_args=None, **request_kwargs):
    errors = []

    def error_callback(**kwargs):
        errors.append(kwargs)
        raise SystemExit(1)

    module = make_controller_module(collection_import, module_args=module_args, error_callback=error_callback)
    with mock.patch('ansible.module_utils.urls.Request.open', new=make_http_error_opener(status_code, body)):
        with pytest.raises(SystemExit):
            module.make_request(method, endpoint, **request_kwargs)
    assert len(errors) == 1, errors
    return errors[0]


def test_403_error_includes_response_detail(collection_import):
    # A 403 body carries the real reason (issue #14375); the failure payload
    # must surface it instead of dropping it behind the generic message.
    body = json.dumps({'detail': 'Related job project_update 86 (successful) is still processing events.'}).encode('utf-8')
    payload = failing_request_payload(collection_import, 403, body, method='DELETE', endpoint='projects/24')

    assert payload['msg'] == "You don't have permission to DELETE to /api/v2/projects/24/ (HTTP 403)."
    assert payload['status_code'] == 403
    assert payload['json'] == {'detail': 'Related job project_update 86 (successful) is still processing events.'}


def test_403_platform_ingress_detail_keeps_hint_and_json(collection_import):
    detail = 'You cannot edit this resource via the platform ingress.'
    body = json.dumps({'detail': detail}).encode('utf-8')
    payload = failing_request_payload(collection_import, 403, body, method='PATCH', endpoint='organizations/1')

    assert 'ansible.platform' in payload['msg']
    assert payload['status_code'] == 403
    assert payload['json'] == {'detail': detail}


def test_500_error_includes_response_body(collection_import):
    body = json.dumps({'detail': 'Internal server error'}).encode('utf-8')
    payload = failing_request_payload(collection_import, 500, body, module_args={'aap_token': 'test-token', 'max_retries': 0})

    assert payload['status_code'] == 500
    assert payload['json'] == {'detail': 'Internal server error'}


def test_500_exhausted_retries_includes_response_body(collection_import):
    body = json.dumps({'detail': 'still down'}).encode('utf-8')
    payload = failing_request_payload(collection_import, 502, body, module_args={'aap_token': 'test-token', 'max_retries': 0})

    assert 'after 0 retries' in payload['msg']
    assert payload['status_code'] == 502
    assert payload['json'] == {'detail': 'still down'}


def test_401_error_includes_response_body(collection_import):
    body = json.dumps({'detail': 'Authentication credentials were not provided.'}).encode('utf-8')
    payload = failing_request_payload(collection_import, 401, body)

    assert payload['status_code'] == 401
    assert payload['json'] == {'detail': 'Authentication credentials were not provided.'}


def test_403_non_json_body_includes_response_text(collection_import):
    payload = failing_request_payload(collection_import, 403, b'<html>proxy error</html>')

    assert payload['msg'] == "You don't have permission to GET to /api/v2/projects/ (HTTP 403)."
    assert payload['status_code'] == 403
    assert payload['text'] == '<html>proxy error</html>'


def test_404_error_includes_response_body(collection_import):
    body = json.dumps({'detail': 'Not found.'}).encode('utf-8')
    payload = failing_request_payload(collection_import, 404, body, endpoint='projects/999')

    assert payload['status_code'] == 404
    assert payload['json'] == {'detail': 'Not found.'}


def test_405_error_includes_response_body(collection_import):
    body = json.dumps({'detail': 'Method "GET" not allowed.'}).encode('utf-8')
    payload = failing_request_payload(collection_import, 405, body)

    assert payload['msg'] == 'Cannot make a request with the GET method to this endpoint /api/v2/projects/'
    assert payload['status_code'] == 405
    assert payload['json'] == {'detail': 'Method "GET" not allowed.'}


def test_404_return_none_on_404_unchanged(collection_import):
    module = make_controller_module(collection_import)
    with mock.patch('ansible.module_utils.urls.Request.open', new=make_http_error_opener(404, b'{"detail": "Not found."}')):
        assert module.make_request('GET', 'projects/999', return_none_on_404=True) is None


def test_400_non_json_error_returns_response_text(collection_import):
    module = make_controller_module(collection_import)
    with mock.patch('ansible.module_utils.urls.Request.open', new=make_http_error_opener(400, b'plain text failure')):
        response = module.make_request('POST', 'projects')

    assert response == {'status_code': 400, 'text': 'plain text failure'}


def test_400_json_error_returns_response_json(collection_import):
    module = make_controller_module(collection_import)
    body = json.dumps({'detail': 'bad request'}).encode('utf-8')
    with mock.patch('ansible.module_utils.urls.Request.open', new=make_http_error_opener(400, body)):
        response = module.make_request('POST', 'projects')

    assert response == {'status_code': 400, 'json': {'detail': 'bad request'}}


class _TruncatedBody:
    def read(self, *args, **kwargs):
        raise IncompleteRead(b'partial body')

    def close(self):
        pass


def make_truncated_http_error_opener(status_code):
    def opener(self, method, url, **kwargs):
        raise HTTPError(url, status_code, 'error', {}, _TruncatedBody())

    return opener


def test_truncated_error_body_does_not_break_retry(collection_import):
    # A retryable 502 whose error body cannot be read must still retry and
    # surface the next attempt's response instead of raising IncompleteRead.
    errors = []
    calls = []

    def error_callback(**kwargs):
        errors.append(kwargs)
        raise SystemExit(1)

    def opener(self, method, url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise HTTPError(url, 502, 'error', {}, _TruncatedBody())
        raise HTTPError(url, 502, 'error', {}, BytesIO(json.dumps({'detail': 'still down'}).encode('utf-8')))

    module = make_controller_module(
        collection_import,
        module_args={'aap_token': 'test-token', 'max_retries': 1, 'retry_backoff_factor': 0},
        error_callback=error_callback,
    )
    with mock.patch('ansible.module_utils.urls.Request.open', new=opener):
        with pytest.raises(SystemExit):
            module.make_request('GET', 'projects')

    assert len(calls) == 2
    assert len(errors) == 1, errors
    assert errors[0]['status_code'] == 502
    assert errors[0]['json'] == {'detail': 'still down'}
    assert 'after 1 retries' in errors[0]['msg']


def test_truncated_error_body_still_returns_none_on_404(collection_import):
    module = make_controller_module(collection_import)
    with mock.patch('ansible.module_utils.urls.Request.open', new=make_truncated_http_error_opener(404)):
        assert module.make_request('GET', 'projects/999', return_none_on_404=True) is None
