# Copyright (c) 2016 Ansible, Inc.
# All Rights Reserved.

import logging

from twilio.rest import Client

from django.utils.encoding import smart_str
from django.utils.translation import gettext_lazy as _

from awx.main.notifications.base import AWXBaseEmailBackend
from awx.main.notifications.custom_notification_base import CustomNotificationBase

logger = logging.getLogger('awx.main.notifications.twilio_backend')


class TwilioBackend(AWXBaseEmailBackend, CustomNotificationBase):
    init_parameters = {
        "account_sid": {"label": "Account SID", "type": "string"},
        "account_token": {"label": "Account Token", "type": "password"},
        "from_number": {"label": "Source Phone Number", "type": "string"},
        "to_numbers": {"label": "Destination SMS Numbers", "type": "list"},
    }
    recipient_parameter = "to_numbers"
    sender_parameter = "from_number"

    def __init__(self, account_sid, account_token, fail_silently=False, **kwargs):
        super(TwilioBackend, self).__init__(fail_silently=fail_silently)
        self.account_sid = account_sid
        self.account_token = account_token

    def send_messages(self, messages):
        sent_messages = 0
        try:
            connection = Client(self.account_sid, self.account_token)
        except Exception as e:
            if not self.fail_silently:
                raise
            logger.error(smart_str(_("Exception connecting to Twilio: {}").format(e)))
            return sent_messages

        for m in messages:
            last_error = None
            for dest in m.to:
                try:
                    logger.debug(smart_str(_("FROM: {} / TO: {}").format(m.from_email, dest)))
                    connection.messages.create(to=dest, from_=m.from_email, body=m.subject)
                    sent_messages += 1
                except Exception as e:
                    logger.error(smart_str(_("Exception sending messages: {}").format(e)))
                    last_error = e
            if not self.fail_silently and last_error is not None:
                raise last_error
        return sent_messages
