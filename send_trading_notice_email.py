"""One SMTP attempt. The calling workflow owns the durable reservation."""
import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage


def deliver(payload, environ=os.environ, smtp_factory=smtplib.SMTP):
    stage = 'failed_pre_send'
    try:
        username = environ['SMTP_USERNAME']
        message = EmailMessage()
        message['From'] = environ.get('ALERT_FROM') or username
        message['To'] = environ['ALERT_TO']
        message['Subject'] = payload['subject']
        message['Message-ID'] = payload['messageId']
        message.set_content(payload['body'])
        with smtp_factory(environ['SMTP_HOST'], int(environ.get('SMTP_PORT') or '587'), timeout=25) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(username, environ['SMTP_PASSWORD'])
            stage = 'uncertain'
            if not smtp.send_message(message):
                stage = 'accepted'
    except (OSError, KeyError, ValueError):
        pass
    return stage


if __name__ == '__main__':
    print(deliver(json.load(sys.stdin)))
