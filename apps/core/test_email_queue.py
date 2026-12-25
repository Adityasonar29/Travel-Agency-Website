import base64
import json
import os
import tempfile
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.core.models import EmailLog, OutboundEmail
from apps.core.utils.email_queue import process_next_email
from apps.core.utils.mailer import _queue_email, send_admin_message


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_PROVIDER="smtp",
)
class OutboundEmailQueueTests(TestCase):
    def setUp(self):
        mail.outbox.clear()

    def test_email_is_queued_before_worker_sends_it(self):
        send_admin_message(
            "traveller@example.com",
            "Your itinerary",
            "Your itinerary is ready.",
        )

        queued_email = OutboundEmail.objects.get()
        email_log = EmailLog.objects.get()
        self.assertEqual(queued_email.status, "queued")
        self.assertEqual(email_log.status, "pending")
        self.assertEqual(mail.outbox, [])

        with self.assertLogs("apps.core.utils.email_queue", level="INFO") as logs:
            self.assertTrue(process_next_email())

        queued_email.refresh_from_db()
        email_log.refresh_from_db()
        self.assertEqual(queued_email.status, "sent")
        self.assertEqual(email_log.status, "sent")
        self.assertEqual(mail.outbox[0].to, ["traveller@example.com"])
        self.assertEqual(mail.outbox[0].body, "Your itinerary is ready.")
        self.assertIn("Email sent to traveller@example.com", logs.output[0])
        self.assertIn("Your itinerary", logs.output[0])

    def test_failed_delivery_is_retried_after_backoff(self):
        send_admin_message(
            "traveller@example.com",
            "Your itinerary",
            "Your itinerary is ready.",
        )
        queued_email = OutboundEmail.objects.get()

        with self.assertLogs("apps.core.utils.email_queue", level="ERROR"):
            with patch(
                "apps.core.utils.email_queue.EmailMultiAlternatives.send",
                side_effect=OSError("SMTP unavailable"),
            ):
                self.assertTrue(process_next_email())

        queued_email.refresh_from_db()
        self.assertEqual(queued_email.status, "queued")
        self.assertEqual(queued_email.attempts, 1)
        self.assertIn("SMTP unavailable", queued_email.last_error)
        self.assertGreater(queued_email.available_at, timezone.now())
        self.assertFalse(process_next_email())
        self.assertEqual(mail.outbox, [])

        queued_email.available_at = timezone.now() - timedelta(seconds=1)
        queued_email.save(update_fields=["available_at"])
        self.assertTrue(process_next_email())

        queued_email.refresh_from_db()
        self.assertEqual(queued_email.status, "sent")
        self.assertEqual(queued_email.attempts, 2)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY="re_test_key",
        RESEND_API_TIMEOUT=15,
        RESEND_REPLY_TO="try.kaivalya24@gmail.com",
    )
    def test_resend_sends_invoice_and_inline_logo_as_attachments(self):
        with tempfile.TemporaryDirectory() as directory:
            invoice_path = os.path.join(directory, "invoice.pdf")
            with open(invoice_path, "wb") as invoice_file:
                invoice_file.write(b"%PDF-test-invoice")

            _queue_email(
                subject="Your invoice",
                to_email="traveller@example.com",
                text_content="Your invoice is attached.",
                html_content='<img src="cid:voyage-logo">',
                attachments=[invoice_path],
            )
            queued_email = OutboundEmail.objects.get()
            email_log = EmailLog.objects.get()
            self.assertEqual(
                base64.b64decode(queued_email.attachment_data[0]["content"]),
                b"%PDF-test-invoice",
            )
            os.remove(invoice_path)

            api_response = MagicMock()
            api_response.__enter__.return_value.read.return_value = (
                b'{"id":"resend-email-123"}'
            )
            with patch(
                "apps.core.utils.email_queue.urlopen",
                return_value=api_response,
            ) as mocked_urlopen:
                with self.assertLogs("apps.core.utils.email_queue", level="INFO") as logs:
                    self.assertTrue(process_next_email())

        request = mocked_urlopen.call_args.args[0]
        payload = json.loads(request.data)
        attachments = payload["attachments"]
        self.assertEqual(payload["to"], ["traveller@example.com"])
        self.assertEqual(payload["reply_to"], "try.kaivalya24@gmail.com")
        self.assertEqual(
            base64.b64decode(attachments[0]["content"]),
            b"%PDF-test-invoice",
        )
        self.assertEqual(attachments[0]["filename"], "invoice.pdf")
        self.assertEqual(attachments[1]["content_id"], "voyage-logo")
        self.assertIn("provider_id=resend-email-123", logs.output[0])

        queued_email = OutboundEmail.objects.get()
        email_log.refresh_from_db()
        self.assertEqual(queued_email.status, "sent")
        self.assertEqual(email_log.status, "sent")
