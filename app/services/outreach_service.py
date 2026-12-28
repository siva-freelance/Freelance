"""Gmail SMTP sending and IMAP reply-sync service backed directly by MongoDB."""

from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import make_msgid, parsedate_to_datetime
import imaplib
import re
import smtplib
import ssl
import time
from typing import Any, Callable

from app.config.settings import Settings
from app.models.repositories import LeadRepository, SentMailRepository


def validate_recipient(email_addr: str, email_status: str = "") -> tuple[bool, str]:
    """Enforce recipient safety guardrails before opening an SMTP session."""
    addr = (email_addr or "").strip().lower()
    st = (email_status or "").lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", addr):
        return False, "invalid email format"
    if "compliance" in addr or "compliance only" in st:
        return False, "compliance-only address"
    if "sbdfintess" in addr:
        return False, "flagged typo (sbdfintess)"
    return True, ""


class OutreachService:
    """Handles lead management, safe SMTP outreach dispatch, and IMAP reply synchronization."""

    def __init__(
        self,
        settings: Settings,
        lead_repo: LeadRepository,
        sent_repo: SentMailRepository,
        smtp_factory: Callable[..., Any] | None = None,
        imap_factory: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._settings = settings
        self._leads = lead_repo
        self._sent = sent_repo
        self._smtp_factory = smtp_factory
        self._imap_factory = imap_factory
        self._sleep = sleep_fn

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

    def send_batch(
        self,
        batch: str,
        limit: int = 10,
        signature: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Preview or send Not Sent leads from MongoDB for a given batch."""
        sig = (signature or self._settings.default_signature).strip()
        docs = self._leads.find_ready_to_send(batch)

        eligible: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        skipped_count = 0

        for doc in docs:
            ok, reason = validate_recipient(doc.get("email", ""), doc.get("email_status", ""))
            if not ok:
                skipped_count += 1
                items.append({
                    "lead_key": doc["lead_key"],
                    "business": doc.get("name", ""),
                    "email": doc.get("email", ""),
                    "subject": doc.get("email_subject", ""),
                    "word_count": 0,
                    "action": "skipped",
                    "reason": reason,
                    "message_id": "",
                })
                continue
            if len(eligible) < limit:
                eligible.append(doc)

        if not eligible or dry_run:
            for doc in eligible:
                body = doc["email_body"].replace("[Your Name]", sig).strip()
                items.append({
                    "lead_key": doc["lead_key"],
                    "business": doc.get("name", ""),
                    "email": doc["email"].strip(),
                    "subject": doc["email_subject"].strip(),
                    "word_count": len(body.split()),
                    "action": "dry_run",
                    "reason": "",
                    "message_id": "",
                })
            return {
                "batch": batch,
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
                recipient = doc["email"].strip()
                subject = doc["email_subject"].strip()
                body = doc["email_body"].replace("[Your Name]", sig).strip()
                message_id = make_msgid()

                msg = EmailMessage()
                msg["From"] = address
                msg["To"] = recipient
                msg["Subject"] = subject
                msg["Message-ID"] = message_id
                msg.set_content(body)
                smtp.send_message(msg)

                now_dt = datetime.now(timezone.utc)
                now_iso = now_dt.isoformat()
                day3 = (now_dt + timedelta(days=3)).strftime("%Y-%m-%d")
                day7 = (now_dt + timedelta(days=7)).strftime("%Y-%m-%d")

                self._sent.record_sent({
                    "message_id": message_id,
                    "lead_key": doc["lead_key"],
                    "batch": doc["batch"],
                    "business": doc.get("name", ""),
                    "recipient": recipient,
                    "subject": subject,
                    "sent_at": now_iso,
                    "replied_at": None,
                    "source": "fastapi_mvc",
                })
                self._leads.update_fields(
                    doc["lead_key"],
                    {
                        "status": "Sent",
                        "message_id": message_id,
                        "send_date": now_iso[:10],
                        "sent_at": now_iso,
                        "day3_followup": day3,
                        "day7_followup": day7,
                    },
                )
                sent_count += 1
                items.append({
                    "lead_key": doc["lead_key"],
                    "business": doc.get("name", ""),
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
            "batch": batch,
            "dry_run": False,
            "sent_count": sent_count,
            "skipped_count": skipped_count,
            "items": items,
        }

    def check_replies(self) -> dict[str, Any]:
        """Inspect Gmail INBOX read-only via IMAP and mark matching replies in MongoDB."""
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

        earliest = min(datetime.fromisoformat(row["sent_at"]) for row in pending)
        since = (earliest - timedelta(days=1)).strftime("%d-%b-%Y")
        found: dict[str, dict[str, Any]] = {}
        bounces: list[dict[str, str]] = []

        with self._open_imap() as inbox:
            inbox.login(address, app_password)
            inbox.select("INBOX", readonly=True)
            status, data = inbox.uid("search", None, "SINCE", since)
            if status != "OK":
                raise imaplib.IMAP4.error("Could not search Gmail INBOX.")

            uids = data[0].split() if data and data[0] else []
            for uid in uids:
                st, fetched = inbox.uid(
                    "fetch",
                    uid,
                    "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE IN-REPLY-TO REFERENCES)])",
                )
                if st != "OK":
                    continue
                raw_headers = next(
                    (part[1] for part in fetched if isinstance(part, tuple) and isinstance(part[1], bytes)),
                    None,
                )
                if raw_headers is None:
                    continue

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

                if "mailer-daemon" in from_hdr.lower() or "delivery status notification" in subj_hdr.lower():
                    bounces.append({
                        "date": reply_date.astimezone(timezone.utc).isoformat(),
                        "from": from_hdr,
                        "subject": subj_hdr,
                    })

                refs = " ".join(str(msg.get(h, "")) for h in ("In-Reply-To", "References"))
                ref_ids = set(re.findall(r"<[^>]+>", refs))

                for row in pending:
                    sent_at = datetime.fromisoformat(row["sent_at"])
                    if sent_at.tzinfo is None:
                        sent_at = sent_at.replace(tzinfo=timezone.utc)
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
                self._leads.update_fields(
                    info["lead_key"],
                    {
                        "status": "Replied",
                        "replied_at": info["replied_at"],
                        "reply_notes": f"Reply from {info['reply_from']} ({info['reply_subject']})",
                    },
                )

        return {
            "checked_inbox_messages": len(uids),
            "pending_sent_count": len(pending),
            "new_replies_found": len(found),
            "bounces_seen": len(bounces),
            "replies": list(found.values()),
            "bounces": bounces,
        }
