import base64
import json
import logging
import mimetypes
import os
from datetime import timedelta
from email.utils import parseaddr
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.core.models import EmailLog, OutboundEmail
from apps.booking.models import Booking

logger = logging.getLogger(__name__)

_DELIVERY_LEASE = timedelta(minutes=5)
_MAX_RETRY_DELAY_SECONDS = 60 * 60


def _persist_legacy_attachments(queued_email):
    if queued_email.attachment_data:
        return

    attachment_paths = []
    attachment_data = []
    for attachment_path in queued_email.attachment_paths:
        if not os.path.isfile(attachment_path):
            booking = Booking.objects.filter(
                invoice_pdf_path=attachment_path
            ).first()
            if booking is None:
                raise FileNotFoundError(
                    f"Queued email attachment does not exist: {attachment_path}"
                )
            attachment_path = booking.generate_invoice()

        with open(attachment_path, "rb") as attachment_file:
            content = attachment_file.read()
        attachment_paths.append(attachment_path)
        attachment_data.append({
            "filename": os.path.basename(attachment_path),
            "content": base64.b64encode(content).decode("ascii"),
            "content_type": mimetypes.guess_type(attachment_path)[0]
            or "application/octet-stream",
        })

    if attachment_data:
        OutboundEmail.objects.filter(pk=queued_email.pk).update(
            attachment_paths=attachment_paths,
            attachment_data=attachment_data,
        )
        queued_email.attachment_paths = attachment_paths
        queued_email.attachment_data = attachment_data


def _send_with_resend(queued_email):
    if not settings.RESEND_API_KEY:
        raise RuntimeError(
            "EMAIL_PROVIDER is set to resend but RESEND_API_KEY is not configured."
        )

    payload = {
        "from": queued_email.sender or settings.DEFAULT_FROM_EMAIL,
        "to": [queued_email.recipient],
        "subject": queued_email.subject,
        "text": queued_email.body_text,
    }
    if settings.RESEND_REPLY_TO:
        payload["reply_to"] = settings.RESEND_REPLY_TO
    if queued_email.body_html:
        payload["html"] = queued_email.body_html

    attachments = []
    if queued_email.attachment_data:
        attachments.extend(queued_email.attachment_data)
    else:
        for attachment_path in queued_email.attachment_paths:
            if not os.path.isfile(attachment_path):
                raise FileNotFoundError(
                    f"Queued email attachment does not exist: {attachment_path}"
                )
            with open(attachment_path, "rb") as attachment_file:
                content = attachment_file.read()
            attachments.append({
                "filename": os.path.basename(attachment_path),
                "content": base64.b64encode(content).decode("ascii"),
                "content_type": mimetypes.guess_type(attachment_path)[0]
                or "application/octet-stream",
            })

    if queued_email.body_html:
        logo_path = os.path.join(settings.BASE_DIR, "static", "images", "voyage-logo.png")
        if os.path.isfile(logo_path):
            with open(logo_path, "rb") as logo_file:
                logo_content = logo_file.read()
            attachments.append({
                "filename": "voyage-logo.png",
                "content": base64.b64encode(logo_content).decode("ascii"),
                "content_type": "image/png",
                "content_id": "voyage-logo",
            })

    if attachments:
        payload["attachments"] = attachments

    request = Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {settings.RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "VoyageTravel/1.0",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=settings.RESEND_API_TIMEOUT) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        response_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Resend API returned HTTP {exc.code}: {response_body[:1000]}"
        ) from exc

    if not isinstance(result, dict) or not result.get("id"):
        raise RuntimeError("Resend API response did not contain an email ID.")
    return result["id"]


def _send_with_brevo(queued_email):
    """Send a queued message through Brevo's HTTPS transactional API."""
    if not settings.BREVO_API_KEY:
        raise RuntimeError(
            "EMAIL_PROVIDER is set to brevo but BREVO_API_KEY is not configured."
        )

    sender = queued_email.sender or settings.DEFAULT_FROM_EMAIL
    sender_name, sender_email = parseaddr(sender)
    if not sender_email:
        raise RuntimeError(f"Invalid sender email address: {sender!r}")

    html_content = queued_email.body_html or ""
    if settings.EMAIL_LOGO_URL:
        html_content = html_content.replace(
            "cid:voyage-logo", settings.EMAIL_LOGO_URL
        )

    payload = {
        "sender": {
            "name": sender_name or "Voyage Travel",
            "email": sender_email,
        },
        "to": [{"email": queued_email.recipient}],
        "subject": queued_email.subject,
        "textContent": queued_email.body_text,
    }
    if html_content:
        payload["htmlContent"] = html_content
    if settings.BREVO_REPLY_TO:
        payload["replyTo"] = {"email": settings.BREVO_REPLY_TO}

    attachments = []
    if queued_email.attachment_data:
        for attachment in queued_email.attachment_data:
            attachments.append({
                "name": attachment["filename"],
                "content": attachment["content"],
            })
    else:
        for attachment_path in queued_email.attachment_paths:
            if not os.path.isfile(attachment_path):
                raise FileNotFoundError(
                    f"Queued email attachment does not exist: {attachment_path}"
                )
            with open(attachment_path, "rb") as attachment_file:
                attachments.append({
                    "name": os.path.basename(attachment_path),
                    "content": base64.b64encode(attachment_file.read()).decode("ascii"),
                })
    if attachments:
        payload["attachment"] = attachments

    request = Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "api-key": settings.BREVO_API_KEY,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "VoyageTravel/1.0",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=settings.BREVO_API_TIMEOUT) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        response_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Brevo API returned HTTP {exc.code}: {response_body[:1000]}"
        ) from exc

    message_id = result.get("messageId") if isinstance(result, dict) else None
    if not message_id:
        raise RuntimeError("Brevo API response did not contain a message ID.")
    return message_id


def _send_with_django_backend(queued_email):
    message = EmailMultiAlternatives(
        queued_email.subject,
        queued_email.body_text,
        queued_email.sender or settings.DEFAULT_FROM_EMAIL,
        [queued_email.recipient],
    )
    if queued_email.body_html:
        message.attach_alternative(queued_email.body_html, "text/html")

        logo_path = os.path.join(settings.BASE_DIR, "static", "images", "voyage-logo.png")
        if os.path.exists(logo_path):
            from email.mime.image import MIMEImage

            with open(logo_path, "rb") as logo_file:
                logo = MIMEImage(logo_file.read(), _subtype="png")
            logo.add_header("Content-ID", "<voyage-logo>")
            logo.add_header("Content-Disposition", "inline", filename="voyage-logo.png")
            message.attach(logo)

    if queued_email.attachment_data:
        for attachment in queued_email.attachment_data:
            message.attach(
                attachment["filename"],
                base64.b64decode(attachment["content"]),
                attachment.get("content_type", "application/octet-stream"),
            )
    else:
        for attachment_path in queued_email.attachment_paths:
            if not os.path.isfile(attachment_path):
                raise FileNotFoundError(
                    f"Queued email attachment does not exist: {attachment_path}"
                )
            message.attach_file(attachment_path)

    sent_count = message.send(fail_silently=False)
    if sent_count != 1:
        raise RuntimeError(
            f"Email backend reported {sent_count} delivered messages."
        )


def process_next_email():
    """Claim and deliver one due email, retrying failures with backoff."""
    now = timezone.now()
    eligible = (
        Q(status="queued", available_at__lte=now)
        | Q(status="sending", locked_until__lte=now)
        | Q(status="sending", locked_until__isnull=True)
    )
    email_id = (
        OutboundEmail.objects.filter(eligible)
        .order_by("available_at", "created_at")
        .values_list("pk", flat=True)
        .first()
    )
    if email_id is None:
        return False

    claimed = OutboundEmail.objects.filter(pk=email_id).filter(eligible).update(
        status="sending",
        locked_until=now + _DELIVERY_LEASE,
        attempts=F("attempts") + 1,
    )
    if not claimed:
        return False

    queued_email = OutboundEmail.objects.select_related("email_log").get(pk=email_id)
    try:
        _persist_legacy_attachments(queued_email)
        if settings.EMAIL_PROVIDER == "resend":
            provider_message_id = _send_with_resend(queued_email)
        elif settings.EMAIL_PROVIDER == "brevo":
            provider_message_id = _send_with_brevo(queued_email)
        else:
            _send_with_django_backend(queued_email)
            provider_message_id = ""
    except Exception as exc:
        retry_delay = min(
            60 * (2 ** min(queued_email.attempts - 1, 6)),
            _MAX_RETRY_DELAY_SECONDS,
        )
        retry_at = timezone.now() + timedelta(seconds=retry_delay)
        OutboundEmail.objects.filter(pk=email_id).update(
            status="queued",
            available_at=retry_at,
            locked_until=None,
            last_error=str(exc),
        )
        if queued_email.email_log_id:
            EmailLog.objects.filter(pk=queued_email.email_log_id).update(
                status="pending",
                error_message=str(exc),
            )
        logger.exception(
            "Email delivery failed for %s (subject=%r, queue_id=%s, attempt=%s); "
            "retry scheduled for %s.",
            queued_email.recipient,
            queued_email.subject,
            email_id,
            queued_email.attempts,
            retry_at.isoformat(),
        )
        return True

    sent_at = timezone.now()
    with transaction.atomic():
        OutboundEmail.objects.filter(pk=email_id).update(
            status="sent",
            locked_until=None,
            last_error="",
            sent_at=sent_at,
        )
        if queued_email.email_log_id:
            EmailLog.objects.filter(pk=queued_email.email_log_id).update(
                status="sent",
                error_message="",
                sent_at=sent_at,
            )
        if queued_email.booking_id:
            booking_update = {
                "invoice_status": "sent",
                "invoice_sent_at": sent_at,
            }
            bookings = Booking.objects.filter(pk=queued_email.booking_id)
            if queued_email.attachment_paths:
                bookings = bookings.filter(
                    invoice_pdf_path__in=queued_email.attachment_paths
                )
            bookings.update(**booking_update)
    logger.info(
        "Email sent to %s (subject=%r, queue_id=%s, attempt=%s%s).",
        queued_email.recipient,
        queued_email.subject,
        email_id,
        queued_email.attempts,
        f", provider_id={provider_message_id}" if provider_message_id else "",
    )
    return True
