import hashlib
import hmac
import json
from unittest import mock

import pytest

from awx.api.versioning import reverse
from awx.api.views.webhooks import BitbucketDcWebhookReceiver
from awx.main.models import Job, JobTemplate

COMMIT = 'a' * 40

REFS_CHANGED_PAYLOAD = {
    'eventKey': 'repo:refs_changed',
    'actor': {'links': {'self': [{'href': 'https://bitbucket.example.com/users/jdoe'}]}},
    'repository': {'links': {'self': [{'href': 'https://bitbucket.example.com/projects/P/repos/r/browse'}]}},
    'changes': [{'toHash': COMMIT}],
}

PR_OPENED_PAYLOAD = {
    'eventKey': 'pr:opened',
    'repository': {'links': {'self': [{'href': 'https://bitbucket.example.com/projects/P/repos/r/browse'}]}},
    'pullRequest': {'toRef': {'latestCommit': COMMIT}},
}


def sign(key, body, alg='sha256'):
    return '{}={}'.format(alg, hmac.new(key.encode(), body, getattr(hashlib, alg)).hexdigest())


@pytest.fixture
def bb_jt(organization_factory, job_template_factory):
    objs = organization_factory("org", superusers=['admin'])
    return job_template_factory("jt", organization=objs.organization, inventory='test_inv', project='test_proj', webhook_service='bitbucket_dc').job_template


@pytest.fixture
def receiver_url(bb_jt):
    return reverse('api:webhook_receiver_bitbucket_dc', kwargs={'model_kwarg': 'job_templates', 'pk': bb_jt.pk})


@pytest.fixture
def send(post, bb_jt, receiver_url):
    """POST a payload to the receiver; signs it with the template's webhook key by default."""

    def _send(payload, event='repo:refs_changed', guid='guid-1', signature=None, alg='sha256', expect=202, url=None, **extra):
        body = json.dumps(payload).encode()
        headers = {'HTTP_X_EVENT_KEY': event, 'HTTP_X_REQUEST_ID': guid}
        if signature is None:
            signature = sign(bb_jt.webhook_key, body, alg)
        if signature:
            headers['HTTP_X_HUB_SIGNATURE'] = signature
        headers.update(extra)
        with mock.patch.object(Job, 'signal_start') as signal_start:
            response = post(url or receiver_url, data=body, content_type='application/json', expect=expect, **headers)
        return response, signal_start

    return _send


@pytest.mark.django_db
class TestBitbucketDcWebhookReceiver:
    def test_refs_changed_launches_job(self, send, bb_jt):
        response, signal_start = send(REFS_CHANGED_PAYLOAD)

        assert response.data == {'message': 'Job queued.'}
        signal_start.assert_called_once()
        job = Job.objects.get(unified_job_template=bb_jt)
        assert job.launch_type == 'webhook'
        assert job.webhook_service == 'bitbucket_dc'
        assert job.webhook_guid == 'guid-1'
        extra_vars = json.loads(job.extra_vars)
        assert extra_vars['tower_webhook_event_type'] == 'repo:refs_changed'
        assert extra_vars['tower_webhook_event_guid'] == 'guid-1'
        assert extra_vars['tower_webhook_event_ref'] == COMMIT
        assert extra_vars['tower_webhook_status_api'] == 'https://bitbucket.example.com/rest/build-status/1.0/commits/{}'.format(COMMIT)
        assert extra_vars['tower_webhook_payload'] == REFS_CHANGED_PAYLOAD

    def test_pr_opened_uses_pull_request_ref(self, send):
        response, signal_start = send(PR_OPENED_PAYLOAD, event='pr:opened')

        assert response.status_code == 202
        signal_start.assert_called_once()
        extra_vars = json.loads(Job.objects.get().extra_vars)
        assert extra_vars['tower_webhook_event_ref'] == COMMIT
        assert extra_vars['tower_webhook_status_api'].endswith('/rest/build-status/1.0/commits/{}'.format(COMMIT))

    @pytest.mark.parametrize('event', ['repo:refs_changed', 'mirror:repo_synchronized', 'pr:opened', 'pr:from_ref_updated', 'pr:modified'])
    def test_handled_events_launch_job(self, send, event):
        payload = dict(PR_OPENED_PAYLOAD if event.startswith('pr:') else REFS_CHANGED_PAYLOAD)
        _, signal_start = send(payload, event=event)

        signal_start.assert_called_once()
        assert Job.objects.count() == 1

    def test_ping_is_ignored_without_signature(self, send):
        response, signal_start = send({}, event='diagnostics:ping', signature='', expect=200)

        assert response.data == {'message': 'Webhook ignored'}
        signal_start.assert_not_called()
        assert Job.objects.count() == 0

    def test_unhandled_event_is_ignored(self, send):
        response, signal_start = send(REFS_CHANGED_PAYLOAD, event='repo:comment:added', expect=200)

        assert response.data == {'message': 'Webhook ignored'}
        signal_start.assert_not_called()
        assert Job.objects.count() == 0

    def test_missing_signature_rejected(self, send):
        _, signal_start = send(REFS_CHANGED_PAYLOAD, signature='', expect=403)

        signal_start.assert_not_called()
        assert Job.objects.count() == 0

    def test_wrong_key_rejected(self, send):
        body = json.dumps(REFS_CHANGED_PAYLOAD).encode()
        _, signal_start = send(REFS_CHANGED_PAYLOAD, signature=sign('not-the-key', body), expect=403)

        signal_start.assert_not_called()
        assert Job.objects.count() == 0

    def test_tampered_body_rejected(self, send, bb_jt):
        signature = sign(bb_jt.webhook_key, b'{"something": "else"}')
        _, signal_start = send(REFS_CHANGED_PAYLOAD, signature=signature, expect=403)

        signal_start.assert_not_called()

    def test_unsupported_hash_algorithm_rejected(self, send, bb_jt):
        body = json.dumps(REFS_CHANGED_PAYLOAD).encode()
        _, signal_start = send(REFS_CHANGED_PAYLOAD, signature=sign(bb_jt.webhook_key, body, 'sha512'), expect=403)

        signal_start.assert_not_called()

    def test_sha1_signature_accepted(self, send):
        _, signal_start = send(REFS_CHANGED_PAYLOAD, alg='sha1')

        signal_start.assert_called_once()

    def test_duplicate_guid_not_relaunched(self, send):
        send(REFS_CHANGED_PAYLOAD)
        response, signal_start = send(REFS_CHANGED_PAYLOAD)

        assert response.data == {'message': 'Webhook previously received, aborting.'}
        signal_start.assert_not_called()
        assert Job.objects.count() == 1

    def test_template_with_other_service_rejected(self, send, bb_jt):
        JobTemplate.objects.filter(pk=bb_jt.pk).update(webhook_service='github')

        _, signal_start = send(REFS_CHANGED_PAYLOAD, expect=403)

        signal_start.assert_not_called()

    def test_unknown_template_rejected(self, send):
        url = reverse('api:webhook_receiver_bitbucket_dc', kwargs={'model_kwarg': 'job_templates', 'pk': 999999})
        _, signal_start = send(REFS_CHANGED_PAYLOAD, url=url, expect=403)

        signal_start.assert_not_called()


class TestBitbucketDcStatusApi:
    """Unit-level checks of get_event_status_api / get_event_ref edge cases."""

    def make(self, event, data):
        view = BitbucketDcWebhookReceiver()
        view.request = mock.Mock(META={'HTTP_X_EVENT_KEY': event}, data=data)
        return view

    def test_actor_link_preferred_over_repository(self):
        view = self.make('repo:refs_changed', REFS_CHANGED_PAYLOAD)
        assert view.get_event_status_api() == 'https://bitbucket.example.com/rest/build-status/1.0/commits/{}'.format(COMMIT)

    def test_falls_back_to_repository_link(self):
        data = {k: v for k, v in REFS_CHANGED_PAYLOAD.items() if k != 'actor'}
        data['repository'] = {'links': {'self': [{'href': 'https://other.example.com:7990/projects/P/repos/r'}]}}
        view = self.make('repo:refs_changed', data)
        assert view.get_event_status_api() == 'https://other.example.com:7990/rest/build-status/1.0/commits/{}'.format(COMMIT)

    def test_no_links_returns_none(self):
        view = self.make('repo:refs_changed', {'changes': [{'toHash': COMMIT}]})
        assert view.get_event_status_api() is None

    def test_deleted_ref_returns_none(self):
        view = self.make('repo:refs_changed', {**REFS_CHANGED_PAYLOAD, 'changes': [{'toHash': '0' * 40}]})
        assert view.get_event_ref() is None
        assert view.get_event_status_api() is None

    def test_unknown_event_has_no_status_api(self):
        view = self.make('repo:comment:added', REFS_CHANGED_PAYLOAD)
        assert view.get_event_status_api() is None

    def test_malformed_payload_yields_no_ref(self):
        view = self.make('repo:refs_changed', {'changes': []})
        assert view.get_event_ref() is None
