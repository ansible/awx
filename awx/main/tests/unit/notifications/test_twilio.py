from unittest import TestCase, mock

from django.core.mail.message import EmailMessage

import awx.main.notifications.twilio_backend as twilio_backend


class TestTwilioBackend(TestCase):
    def setUp(self):
        patcher = mock.patch.object(twilio_backend, 'Client')
        self.client = patcher.start()
        self.addCleanup(patcher.stop)
        self.create_message = self.client.return_value.messages.create
        self.message = EmailMessage('test subject', 'test body', '+15550100001', ['+15550100002', '+15550100003'])

    def test_send_messages(self):
        backend = twilio_backend.TwilioBackend('account', 'token')
        self.assertEqual(backend.send_messages([self.message]), 2)
        self.create_message.assert_has_calls(
            [
                mock.call(to='+15550100002', from_='+15550100001', body='test subject'),
                mock.call(to='+15550100003', from_='+15550100001', body='test subject'),
            ]
        )

    def test_send_failure_preserves_exception_and_attempts_remaining_recipients(self):
        error = ValueError('SMS rejected')
        self.create_message.side_effect = [error, None]
        backend = twilio_backend.TwilioBackend('account', 'token')
        with self.assertRaises(ValueError) as raised:
            backend.send_messages([self.message])
        self.assertIs(raised.exception, error)
        self.assertEqual(self.create_message.call_count, 2)

    def test_silent_send_failure_counts_successes(self):
        self.create_message.side_effect = [ValueError('SMS rejected'), None]
        backend = twilio_backend.TwilioBackend('account', 'token', fail_silently=True)
        self.assertEqual(backend.send_messages([self.message]), 1)
        self.assertEqual(self.create_message.call_count, 2)

    def test_connection_failure_preserves_exception(self):
        error = ValueError('Client initialization failed')
        self.client.side_effect = error
        backend = twilio_backend.TwilioBackend('account', 'token')
        with self.assertRaises(ValueError) as raised:
            backend.send_messages([self.message])
        self.assertIs(raised.exception, error)
        self.create_message.assert_not_called()

    def test_silent_connection_failure_returns_zero(self):
        self.client.side_effect = ValueError('Client initialization failed')
        backend = twilio_backend.TwilioBackend('account', 'token', fail_silently=True)
        with mock.patch.object(twilio_backend.logger, 'error') as log_error:
            self.assertEqual(backend.send_messages([self.message]), 0)
        log_error.assert_called_once()
        self.create_message.assert_not_called()
