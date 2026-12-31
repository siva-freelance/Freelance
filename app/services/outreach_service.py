"""Gmail SMTP sending, IMAP reply-sync, follow-up reminders, and lead lifecycle service."""

from datetime import datetime, timedelta, timezone
import base64
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import make_msgid, parsedate_to_datetime
import json
import imaplib
import logging
import re
import smtplib
import ssl
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from pymongo.errors import PyMongoError

from app.config.settings import Settings
from app.models.dtos import (
    LeadCreateDTO,
    LeadStatusUpdateDTO,
    LeadTemplateUpdateDTO,
    normalize_template_placeholders,
)
from app.models.repositories import LeadRepository, SentMailRepository
from app.services.correlation import log_event

logger = logging.getLogger("freelance_mvc")

_E164_CANDIDATE = re.compile(r"(?<!\w)\+\d[\d\s().-]{6,}\d(?!\w)")


def _extract_e164_phone(contact: str) -> str:
    """Return a clearly international phone number; never guess a country code."""
    for candidate in _E164_CANDIDATE.findall(contact or ""):
        digits = re.sub(r"\D", "", candidate)
        if 8 <= len(digits) <= 15:
            return f"+{digits}"
    raise ValueError("Lead must contain a phone number in international +country-code format.")


class PhoneOutreachSendError(RuntimeError):
    """Provider failure while dispatching an approved SMS/WhatsApp message."""


def validate_recipient(email_addr: str, email_status: str = "") -> tuple[bool, str]:
    """Enforce recipient safety guardrails before opening an SMTP session."""
    addr = (email_addr or "").strip().lower()
    st = (email_status or "").lower()
    if "\r" in addr or "\n" in addr:
        return False, "invalid header characters in email"
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", addr):
        return False, "invalid email format"
    if "compliance" in addr or "compliance only" in st:
        return False, "compliance-only address"
    if "sbdfintess" in addr:
        return False, "flagged typo (sbdfintess)"
    return True, ""


def _parse_utc_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _slugify_key(value: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", value.strip().lower()).strip("_")
    return slug or "lead"


def _format_email_body(body: str, signature: str) -> str:
    """Replace legacy signature placeholders with the standard Regards closing."""
    sig = signature.strip() or "Siva"
    cleaned = normalize_template_placeholders(body.strip(), sig)
    if re.search(rf"(?:Best|Regards),\s*{re.escape(sig)}\s*$", cleaned, re.IGNORECASE):
        return re.sub(rf"(?i)\s*Best,\s*({re.escape(sig)})\s*$", f"\n\nRegards,\n{sig}", cleaned).lstrip()
    return f"{cleaned.rstrip()}\n\nRegards,\n{sig}".lstrip()


def _build_email_message(sender: str, recipient: str, subject: str, body: str, message_id: str) -> EmailMessage:
    if "\r" in subject or "\n" in subject:
        raise ValueError("Email subject cannot contain CR or LF characters.")
    if "\r" in recipient or "\n" in recipient:
        raise ValueError("Recipient email cannot contain CR or LF characters.")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg.set_content(body)
    return msg


class OutreachService:
    """Handles lead management, atomic SMTP outreach dispatch, IMAP reply sync, and follow-ups."""

    IMAP_FETCH_CHUNK_SIZE = 100
    BOUNCE_SENDERS = ("mailer-daemon", "postmaster@")
    BOUNCE_SUBJECTS = ("delivery status notification", "undelivered mail")
    CLOSED_FOLLOWUP_STATUSES = {"Won", "Skipped", "Call Booked", "Replied"}

    def __init__(
        self,
        settings: Settings,
        lead_repo: LeadRepository,
        sent_repo: SentMailRepository,
        smtp_factory: Callable[..., Any] | None = None,
        imap_factory: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        twilio_sender: Callable[[str, str, str], str] | None = None,
    ) -> None:
        self._settings = settings
        self._leads = lead_repo
        self._sent = sent_repo
        self._smtp_factory = smtp_factory
        self._imap_factory = imap_factory
        self._sleep = sleep_fn
        self._twilio_sender = twilio_sender

    def _require_gmail_creds(self) -> tuple[str, str]:
        if not self._settings.gmail_address or not self._settings.gmail_app_password:
            raise ValueError("GMAIL_ADDRESS and GMAIL_APP_PASSWORD must be configured in .env.")
        return self._settings.gmail_address, self._settings.gmail_app_password

    def _open_smtp(self):
        if self._smtp_factory is not None:
            return self._smtp_factory()
        context = ssl.create_default_context()
        return smtplib.SMTP_SSL(
            self._settings.smtp_host,
            self._settings.smtp_port,
            context=context,
            timeout=self._settings.network_timeout_seconds,
        )

    def _open_imap(self):
        if self._imap_factory is not None:
            return self._imap_factory()
        context = ssl.create_default_context()
        return imaplib.IMAP4_SSL(
            self._settings.imap_host,
            self._settings.imap_port,
            ssl_context=context,
            timeout=self._settings.network_timeout_seconds,
        )

    def _persist_post_smtp_state(
        self,
        lead_key: str,
        batch: str,
        business: str,
        recipient: str,
        subject: str,
        message_id: str,
        source: str,
    ) -> None:
        """Persist sent_mail and lead Sent state with bounded retry after SMTP dispatch."""
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        day3 = (now_dt + timedelta(days=3)).strftime("%Y-%m-%d")
        day7 = (now_dt + timedelta(days=7)).strftime("%Y-%m-%d")
        last_exc: Exception | None = None

        for attempt in range(2):
            try:
                self._sent.record_sent({
                    "message_id": message_id,
                    "lead_key": lead_key,
                    "batch": batch,
                    "business": business,
                    "recipient": recipient,
                    "subject": subject,
                    "sent_at": now_iso,
                    "replied_at": None,
                    "source": source,
                })
                self._leads.update_fields(
                    lead_key,
                    {
                        "status": "Sent",
                        "message_id": message_id,
                        "send_date": now_iso[:10],
                        "sent_at": now_iso,
                        "day3_followup": day3,
                        "day7_followup": day7,
                        "pending_message_id": "",
                    },
                )
                return
            except PyMongoError as exc:
                last_exc = exc
                log_event(
                    logger,
                    "outreach_post_smtp_db_retry",
                    level=logging.WARNING,
                    lead_key=lead_key,
                    message_id=message_id,
                    attempt=attempt + 1,
                    error=type(exc).__name__,
                )
                if attempt == 0:
                    self._sleep(0.25)

        log_event(
            logger,
            "outreach_post_smtp_db_failed",
            level=logging.ERROR,
            lead_key=lead_key,
            message_id=message_id,
            recipient=recipient,
            error=type(last_exc).__name__ if last_exc else "PyMongoError",
        )
        assert last_exc is not None
        raise last_exc

    def upsert_lead(self, payload: LeadCreateDTO) -> dict[str, Any]:
        """Build domain defaults and upsert lead without overwriting existing workflow status."""
        if payload.lead_key:
            lead_key = payload.lead_key.replace("/", "_")
        else:
            suffix = str(payload.rank) if payload.rank else _slugify_key(payload.name)
            lead_key = f"{_slugify_key(payload.batch)}:{suffix}"

        doc = {
            "lead_key": lead_key,
            "batch": payload.batch,
            "segment": payload.segment,
            "rank": payload.rank,
            "name": payload.name,
            "location": payload.location,
            "category": payload.category,
            "channel": payload.channel,
            "email": payload.email,
            "email_status": payload.email_status,
            "phone_or_social": payload.phone_or_social,
            "website_or_link": payload.website_or_link,
            "problems": payload.problems,
            "message_ready": "Y" if payload.email_body else "N",
            "email_subject": payload.email_subject,
            "email_body": normalize_template_placeholders(payload.email_body, self._settings.default_signature),
            "offer_anchor": payload.offer_anchor,
            "status": "Not Sent",
            "next_step": payload.next_step,
            "imported_at": datetime.now(timezone.utc).isoformat(),
        }
        return self._leads.upsert_one(doc)

    def update_lead_status(self, lead_key: str, payload: LeadStatusUpdateDTO) -> dict[str, Any]:
        """Update a lead's workflow status cleanly via service boundary."""
        if payload.status == "Sending":
            raise ValueError("'Sending' is an internal lock state and cannot be set manually.")
        fields: dict[str, str] = {"status": payload.status}
        if payload.reply_notes is not None:
            fields["reply_notes"] = payload.reply_notes
        if payload.next_step is not None:
            fields["next_step"] = payload.next_step
        updated = self._leads.update_fields(lead_key, fields)
        if updated is None:
            raise LookupError(f"Lead '{lead_key}' not found.")
        return updated

    def update_lead_template(self, lead_key: str, payload: LeadTemplateUpdateDTO) -> dict[str, Any]:
        """Edit and persist a lead's email template (and optional recipient email) directly in MongoDB."""
        existing = self._leads.get_by_key(lead_key)
        if existing is None:
            raise LookupError(f"Lead '{lead_key}' not found.")
        if existing.get("status") == "Sending":
            raise ValueError("Cannot edit mail template while lead email is actively Sending.")

        fields: dict[str, Any] = {
            "email_subject": payload.email_subject,
            "email_body": _format_email_body(payload.email_body, self._settings.default_signature),
            "message_ready": "Y",
            "template_edited_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        existing_email = str(existing.get("email") or "").strip().lower()
        if payload.email is not None:
            clean_email = payload.email.strip().lower()
            if clean_email != existing_email:
                if clean_email:
                    ok, reason = validate_recipient(clean_email)
                    if not ok:
                        raise ValueError(reason)
                    fields["email"] = clean_email
                    fields["email_status"] = "Edited in UI"
                    fields["channel"] = "Email"
                else:
                    fields["email"] = ""
                    fields["email_status"] = "No Email Set"

        updated = self._leads.update_fields(lead_key, fields)
        if updated is None:
            raise LookupError(f"Lead '{lead_key}' not found.")
        return updated

    def _dispatch_lead_docs(
        self,
        *,
        docs: list[dict[str, Any]],
        label: str,
        limit: int,
        signature: str | None,
        dry_run: bool,
        source_tag: str,
    ) -> dict[str, Any]:
        """Validate, preview, or atomically send eligible lead docs via Gmail SMTP."""
        sig = (signature or self._settings.default_signature).strip()
        eligible: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        skipped_count = 0

        for doc in docs:
            if len(eligible) >= limit:
                break
            email_val = doc.get("email") or ""
            body_val = doc.get("email_body") or ""
            subj_val = doc.get("email_subject") or ""
            if (
                not isinstance(body_val, str)
                or not body_val.strip()
                or not isinstance(subj_val, str)
                or not subj_val.strip()
                or "\r" in subj_val
                or "\n" in subj_val
            ):
                skipped_count += 1
                items.append({
                    "lead_key": doc["lead_key"],
                    "business": doc.get("name", ""),
                    "email": str(email_val),
                    "subject": str(subj_val).replace("\r", " ").replace("\n", " "),
                    "word_count": 0,
                    "action": "skipped",
                    "reason": "missing or invalid email subject or body",
                    "message_id": "",
                })
                continue

            ok, reason = validate_recipient(email_val, doc.get("email_status", ""))
            if not ok:
                skipped_count += 1
                items.append({
                    "lead_key": doc["lead_key"],
                    "business": doc.get("name", ""),
                    "email": str(email_val),
                    "subject": subj_val.strip(),
                    "word_count": 0,
                    "action": "skipped",
                    "reason": reason,
                    "message_id": "",
                })
                continue
            eligible.append(doc)

        if not eligible or dry_run:
            for doc in eligible:
                body = _format_email_body(str(doc.get("email_body") or ""), sig)
                items.append({
                    "lead_key": doc["lead_key"],
                    "business": doc.get("name", ""),
                    "email": (doc.get("email") or "").strip(),
                    "subject": (doc.get("email_subject") or "").strip(),
                    "word_count": len(body.split()),
                    "action": "dry_run",
                    "reason": "",
                    "message_id": "",
                })
            return {
                "batch": label,
                "dry_run": dry_run,
                "sent_count": 0,
                "skipped_count": skipped_count,
                "items": items,
            }

        address, app_password = self._require_gmail_creds()
        sent_count = 0

        with self._open_smtp() as smtp:
            smtp.login(address, app_password)
            for idx, doc in enumerate(eligible):
                lead_key = doc["lead_key"]
                recipient = (doc.get("email") or "").strip()
                subject = (doc.get("email_subject") or "").strip()
                body = _format_email_body(str(doc.get("email_body") or ""), sig)
                message_id = make_msgid()
                msg = _build_email_message(address, recipient, subject, body, message_id)

                claimed = self._leads.claim_for_send(
                    lead_key,
                    pending_fields={
                        "pending_message_id": message_id,
                        "claimed_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                if claimed is None:
                    skipped_count += 1
                    items.append({
                        "lead_key": lead_key,
                        "business": doc.get("name", ""),
                        "email": recipient,
                        "subject": subject,
                        "word_count": 0,
                        "action": "skipped",
                        "reason": "already claimed or sent concurrently",
                        "message_id": "",
                    })
                    continue

                try:
                    smtp.send_message(msg)
                except Exception:
                    self._leads.update_fields(lead_key, {"status": "Not Sent", "pending_message_id": ""})
                    raise

                lead_batch = claimed.get("batch", label)
                log_event(logger, "outreach_smtp_sent", lead_key=lead_key, batch=lead_batch, message_id=message_id)
                self._persist_post_smtp_state(
                    lead_key=lead_key,
                    batch=lead_batch,
                    business=claimed.get("name", ""),
                    recipient=recipient,
                    subject=subject,
                    message_id=message_id,
                    source=source_tag,
                )
                sent_count += 1
                items.append({
                    "lead_key": lead_key,
                    "business": claimed.get("name", ""),
                    "email": recipient,
                    "subject": subject,
                    "word_count": len(body.split()),
                    "action": "sent",
                    "reason": "",
                    "message_id": message_id,
                })
                if idx < len(eligible) - 1 and self._settings.smtp_send_delay_seconds > 0:
                    self._sleep(self._settings.smtp_send_delay_seconds)

        return {
            "batch": label,
            "dry_run": False,
            "sent_count": sent_count,
            "skipped_count": skipped_count,
            "items": items,
        }

    def send_batch(
        self,
        batch: str,
        limit: int = 10,
        signature: str | None = None,
        dry_run: bool = True,
        approved: bool = False,
    ) -> dict[str, Any]:
        """Preview or atomically send Not Sent leads from MongoDB for a given batch."""
        if not dry_run and not approved:
            raise ValueError("Set approved=true after reviewing the dry-run preview before sending.")
        docs = self._leads.find_ready_to_send(batch)
        return self._dispatch_lead_docs(
            docs=docs,
            label=batch,
            limit=limit,
            signature=signature,
            dry_run=dry_run,
            source_tag="fastapi_mvc",
        )

    def send_search_leads(
        self,
        *,
        lead_key: str | None = None,
        batch: str | None = None,
        limit: int = 10,
        signature: str | None = None,
        approved: bool = False,
    ) -> dict[str, Any]:
        """Preview (approved=false) or send stored templates to respective DB client(s) when approved=true."""
        if lead_key:
            lead = self._leads.get_by_key(lead_key)
            if lead is None:
                raise LookupError(f"Lead '{lead_key}' was not found.")
            if lead.get("status") != "Not Sent":
                raise ValueError("Only leads with status 'Not Sent' can be sent.")
            if not approved:
                return self._dispatch_lead_docs(
                    docs=[lead],
                    label=lead.get("batch", "search_send"),
                    limit=1,
                    signature=signature,
                    dry_run=True,
                    source_tag="search_send",
                )
            return self.send_approved_lead(lead_key=lead_key, signature=signature)

        docs = self._leads.find_ready_to_send(batch)
        return self._dispatch_lead_docs(
            docs=docs,
            label=batch or "all_ready_leads",
            limit=limit,
            signature=signature,
            dry_run=not approved,
            source_tag="search_send",
        )

    def send_approved_lead(
        self,
        lead_key: str,
        signature: str | None = None,
    ) -> dict[str, Any]:
        """Atomically send one specifically approved lead email with pre-SMTP claim rollback."""
        lead = self._leads.get_by_key(lead_key)
        if lead is None:
            raise LookupError(f"Lead '{lead_key}' was not found.")
        if lead.get("status") != "Not Sent":
            raise ValueError("Only leads with status 'Not Sent' can be sent.")

        address, app_password = self._require_gmail_creds()
        sig = (signature or self._settings.default_signature).strip()

        recipient = str(lead.get("email") or "").strip()
        subject = str(lead.get("email_subject") or "").strip()
        body = _format_email_body(str(lead.get("email_body") or ""), sig)
        if not subject or not body:
            raise ValueError("Lead must have a saved email subject and body before sending.")
        ok, reason = validate_recipient(recipient, str(lead.get("email_status") or ""))
        if not ok:
            raise ValueError(f"Lead recipient is not eligible: {reason}.")

        message_id = make_msgid()
        msg = _build_email_message(address, recipient, subject, body, message_id)

        claimed = self._leads.claim_for_send(
            lead_key,
            pending_fields={
                "pending_message_id": message_id,
                "claimed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        if claimed is None:
            raise ValueError("Lead is already claimed or was sent concurrently.")

        try:
            with self._open_smtp() as smtp:
                smtp.login(address, app_password)
                smtp.send_message(msg)
        except Exception:
            self._leads.update_fields(lead_key, {"status": "Not Sent", "pending_message_id": ""})
            raise

        log_event(logger, "outreach_smtp_sent", lead_key=lead_key, message_id=message_id, source="approved_single_lead")
        self._persist_post_smtp_state(
            lead_key=lead_key,
            batch=claimed.get("batch", ""),
            business=claimed.get("name", ""),
            recipient=recipient,
            subject=subject,
            message_id=message_id,
            source="approved_single_lead",
        )
        return {
            "batch": claimed.get("batch", ""),
            "dry_run": False,
            "sent_count": 1,
            "skipped_count": 0,
            "items": [{
                "lead_key": lead_key,
                "business": claimed.get("name", ""),
                "email": recipient,
                "subject": subject,
                "word_count": len(body.split()),
                "action": "sent",
                "reason": "",
                "message_id": message_id,
            }],
        }

    def _send_twilio_message(
        self,
        to_number: str,
        from_number: str,
        message: str,
        content_sid: str = "",
    ) -> str:
        if self._twilio_sender is not None:
            return self._twilio_sender(to_number, from_number, message)

        account_sid = self._settings.twilio_account_sid
        auth_token = self._settings.twilio_auth_token
        credentials = base64.b64encode(f"{account_sid}:{auth_token}".encode("utf-8")).decode("ascii")
        endpoint = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
        fields = {"To": to_number, "From": from_number}
        if content_sid:
            fields["ContentSid"] = content_sid
            fields["ContentVariables"] = json.dumps({"1": message})
        else:
            fields["Body"] = message
        request = Request(
            endpoint,
            data=urlencode(fields).encode("utf-8"),
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        with urlopen(request, timeout=self._settings.network_timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8"))
        message_sid = payload.get("sid")
        if not isinstance(message_sid, str) or not message_sid:
            raise RuntimeError("Twilio response did not contain a message ID.")
        return message_sid

    def send_approved_phone_outreach(
        self,
        *,
        lead_key: str,
        message: str,
        approved: bool,
        recipient_opted_in: bool,
    ) -> dict[str, Any]:
        """Send one approved, consent-confirmed message through SMS and WhatsApp."""
        if not approved:
            raise ValueError("Explicit approval is required before sending phone outreach.")
        if not recipient_opted_in:
            raise ValueError("Recipient opt-in confirmation is required before sending phone outreach.")

        text = message.strip()
        if not text:
            raise ValueError("Message cannot be empty.")
        if len(text) > 1600:
            raise ValueError("Phone outreach message cannot exceed 1600 characters.")

        lead = self._leads.get_by_key(lead_key)
        if lead is None:
            raise LookupError(f"Lead '{lead_key}' was not found.")
        phone_number = _extract_e164_phone(str(lead.get("phone_or_social") or ""))

        account_sid = self._settings.twilio_account_sid.strip()
        auth_token = self._settings.twilio_auth_token.strip()
        sms_from_raw = self._settings.twilio_sms_from.strip()
        whatsapp_from_raw = self._settings.twilio_whatsapp_from.strip()
        if not account_sid or not auth_token:
            raise ValueError("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be configured.")
        if not sms_from_raw or not whatsapp_from_raw:
            raise ValueError("TWILIO_SMS_FROM and TWILIO_WHATSAPP_FROM must be configured.")
        sms_from = _extract_e164_phone(sms_from_raw)
        whatsapp_from_value = whatsapp_from_raw.removeprefix("whatsapp:")
        whatsapp_from = f"whatsapp:{_extract_e164_phone(whatsapp_from_value)}"

        claimed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        claimed = self._leads.claim_for_phone_outreach(
            lead_key,
            {
                "phone_outreach.status": "sending",
                "phone_outreach.message": text,
                "phone_outreach.phone_number": phone_number,
                "phone_outreach.opted_in_confirmed_at": claimed_at,
                "phone_outreach.claimed_at": claimed_at,
            },
        )
        if claimed is None:
            raise ValueError("Phone outreach was already attempted or is currently in progress.")

        channels = (
            ("sms", phone_number, sms_from, ""),
            (
                "whatsapp",
                f"whatsapp:{phone_number}",
                whatsapp_from,
                self._settings.twilio_whatsapp_content_sid.strip(),
            ),
        )
        message_ids: dict[str, str] = {}
        attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for channel, recipient, sender, content_sid in channels:
            try:
                message_ids[channel] = self._send_twilio_message(recipient, sender, text, content_sid)
            except (HTTPError, URLError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                status = "partial" if message_ids else "failed"
                self._leads.update_fields(
                    lead_key,
                    {
                        "phone_outreach.status": status,
                        "phone_outreach.channels_sent": list(message_ids),
                        "phone_outreach.provider_message_ids": message_ids,
                        "phone_outreach.error": type(exc).__name__,
                        "phone_outreach.finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    },
                )
                log_event(
                    logger,
                    "phone_outreach_send_failed",
                    level=logging.ERROR,
                    lead_key=lead_key,
                    failed_channel=channel,
                    sent_channels=list(message_ids),
                    error=type(exc).__name__,
                )
                if message_ids:
                    raise PhoneOutreachSendError(
                        f"{', '.join(message_ids)} was sent, but {channel} failed. Do not retry; check Twilio first."
                    ) from exc
                raise PhoneOutreachSendError(f"Twilio could not send the {channel} message.") from exc

        finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._leads.update_fields(
            lead_key,
            {
                "phone_outreach.status": "sent",
                "phone_outreach.channels_sent": ["sms", "whatsapp"],
                "phone_outreach.provider_message_ids": message_ids,
                "phone_outreach.attempted_at": attempted_at,
                "phone_outreach.finished_at": finished_at,
            },
        )
        log_event(
            logger,
            "phone_outreach_sent",
            lead_key=lead_key,
            channels=["sms", "whatsapp"],
            provider_message_ids=message_ids,
        )
        return {
            "lead_key": lead_key,
            "business": str(lead.get("name") or ""),
            "phone_number": phone_number,
            "status": "sent",
            "channels_sent": ["sms", "whatsapp"],
            "provider_message_ids": message_ids,
        }

    def check_replies(self) -> dict[str, Any]:
        """Inspect Gmail INBOX read-only via chunked IMAP FETCH and sync replies to MongoDB."""
        address, app_password = self._require_gmail_creds()
        pending = self._sent.list_pending_replies()
        if not pending:
            return {
                "checked_inbox_messages": 0,
                "pending_sent_count": 0,
                "new_replies_found": 0,
                "bounces_seen": 0,
                "replies": [],
                "bounces": [],
            }

        pending_dates = []
        for row in pending:
            try:
                pending_dates.append(_parse_utc_iso(row["sent_at"]))
            except (KeyError, TypeError, ValueError):
                continue
        earliest = min(pending_dates) if pending_dates else datetime.now(timezone.utc)
        since = (earliest - timedelta(days=1)).strftime("%d-%b-%Y")

        found: dict[str, dict[str, Any]] = {}
        bounces: list[dict[str, str]] = []

        with self._open_imap() as inbox:
            inbox.login(address, app_password)
            sel_status, _sel_data = inbox.select("INBOX", readonly=True)
            if sel_status != "OK":
                raise imaplib.IMAP4.error("Could not select Gmail INBOX.")
            status, data = inbox.uid("search", None, "SINCE", since)
            if status != "OK":
                raise imaplib.IMAP4.error("Could not search Gmail INBOX.")

            uids = data[0].split() if data and data[0] else []
            for start in range(0, len(uids), self.IMAP_FETCH_CHUNK_SIZE):
                chunk = uids[start : start + self.IMAP_FETCH_CHUNK_SIZE]
                uid_spec = b",".join(chunk)
                st, fetched = inbox.uid(
                    "fetch",
                    uid_spec,
                    "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE IN-REPLY-TO REFERENCES)])",
                )
                if st != "OK" or not fetched:
                    continue

                raw_parts = [
                    part[1]
                    for part in fetched
                    if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes)
                ]
                for raw_headers in raw_parts:
                    msg = BytesParser(policy=policy.default).parsebytes(raw_headers)
                    from_hdr = str(msg.get("From", ""))
                    subj_hdr = str(msg.get("Subject", ""))
                    try:
                        reply_date = parsedate_to_datetime(str(msg.get("Date", "")))
                    except (TypeError, ValueError):
                        continue
                    if reply_date is None:
                        continue
                    if reply_date.tzinfo is None:
                        reply_date = reply_date.replace(tzinfo=timezone.utc)

                    low_from = from_hdr.lower()
                    low_subj = subj_hdr.lower()
                    if any(s in low_from for s in self.BOUNCE_SENDERS) or any(s in low_subj for s in self.BOUNCE_SUBJECTS):
                        bounces.append({
                            "date": reply_date.astimezone(timezone.utc).isoformat(),
                            "from": from_hdr,
                            "subject": subj_hdr,
                        })
                        continue

                    refs = " ".join(str(msg.get(h, "")) for h in ("In-Reply-To", "References"))
                    ref_ids = set(re.findall(r"<[^>]+>", refs))

                    for row in pending:
                        try:
                            sent_at = _parse_utc_iso(row["sent_at"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        if reply_date <= sent_at:
                            continue
                        if row["message_id"] in ref_ids:
                            found[row["message_id"]] = {
                                "replied_at": reply_date.astimezone(timezone.utc).isoformat(),
                                "reply_from": from_hdr,
                                "reply_subject": subj_hdr,
                                "lead_key": row.get("lead_key"),
                                "recipient": row.get("recipient"),
                            }

        for mid, info in found.items():
            self._sent.mark_replied(
                mid,
                {
                    "replied_at": info["replied_at"],
                    "reply_from": info["reply_from"],
                    "reply_subject": info["reply_subject"],
                },
            )
            if info.get("lead_key"):
                self._leads.mark_replied_if_sent(
                    info["lead_key"],
                    {
                        "status": "Replied",
                        "replied_at": info["replied_at"],
                        "reply_notes": f"Reply from {info['reply_from']} ({info['reply_subject']})",
                    },
                )

        log_event(
            logger,
            "outreach_check_replies",
            checked=len(uids),
            replies=len(found),
            bounces=len(bounces),
        )
        return {
            "checked_inbox_messages": len(uids),
            "pending_sent_count": len(pending),
            "new_replies_found": len(found),
            "bounces_seen": len(bounces),
            "replies": list(found.values()),
            "bounces": bounces,
        }

    def list_due_followups(self, after_days: int = 3) -> dict[str, Any]:
        """List unreplied sent emails >= after_days old using batched lead status lookup (no N+1)."""
        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(days=after_days)
        pending = self._sent.list_pending_replies()
        statuses = self._leads.get_statuses_by_keys([row.get("lead_key", "") for row in pending])

        due = []
        for row in pending:
            lead_key = row.get("lead_key", "")
            if lead_key and statuses.get(lead_key) in self.CLOSED_FOLLOWUP_STATUSES:
                continue
            try:
                sent_at = _parse_utc_iso(row["sent_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if sent_at <= cutoff:
                due.append({
                    "message_id": row["message_id"],
                    "lead_key": lead_key,
                    "business": row.get("business", ""),
                    "recipient": row.get("recipient", ""),
                    "subject": row.get("subject", ""),
                    "sent_at": row.get("sent_at", ""),
                    "age_days": (now_utc - sent_at).days,
                })
        due.sort(key=lambda item: item["sent_at"])
        return {"after_days": after_days, "due_count": len(due), "items": due}
