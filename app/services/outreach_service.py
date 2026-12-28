"""Gmail SMTP sending, IMAP reply-sync, follow-up reminders, and lead lifecycle service."""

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
from app.models.dtos import LeadCreateDTO
from app.models.repositories import LeadRepository, SentMailRepository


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


class OutreachService:
    """Handles lead management, atomic SMTP outreach dispatch, IMAP reply sync, and follow-ups."""

    IMAP_FETCH_CHUNK_SIZE = 100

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
            "email_body": payload.email_body,
            "offer_anchor": payload.offer_anchor,
            "status": "Not Sent",
            "next_step": payload.next_step,
            "imported_at": datetime.now(timezone.utc).isoformat(),
        }
        return self._leads.upsert_one(doc)

    def send_batch(
        self,
        batch: str,
        limit: int = 10,
        signature: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Preview or atomically send Not Sent leads from MongoDB for a given batch."""
        sig = (signature or self._settings.default_signature).strip()
        docs = self._leads.find_ready_to_send(batch)

        eligible: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        skipped_count = 0

        for doc in docs:
            email_val = doc.get("email") or ""
            body_val = doc.get("email_body") or ""
            subj_val = doc.get("email_subject") or ""
            if not isinstance(body_val, str) or not body_val.strip() or not isinstance(subj_val, str) or not subj_val.strip():
                skipped_count += 1
                items.append({
                    "lead_key": doc["lead_key"],
                    "business": doc.get("name", ""),
                    "email": str(email_val),
                    "subject": str(subj_val),
                    "word_count": 0,
                    "action": "skipped",
                    "reason": "missing email subject or body",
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
            if len(eligible) < limit:
                eligible.append(doc)

        if not eligible or dry_run:
            for doc in eligible:
                body = (doc.get("email_body") or "").replace("[Your Name]", sig).strip()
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
                lead_key = doc["lead_key"]
                claimed = self._leads.claim_for_send(lead_key)
                if claimed is None:
                    skipped_count += 1
                    items.append({
                        "lead_key": lead_key,
                        "business": doc.get("name", ""),
                        "email": (doc.get("email") or "").strip(),
                        "subject": (doc.get("email_subject") or "").strip(),
                        "word_count": 0,
                        "action": "skipped",
                        "reason": "already claimed or sent concurrently",
                        "message_id": "",
                    })
                    continue

                recipient = (claimed.get("email") or "").strip()
                subject = (claimed.get("email_subject") or "").strip()
                body = (claimed.get("email_body") or "").replace("[Your Name]", sig).strip()
                message_id = make_msgid()

                msg = EmailMessage()
                msg["From"] = address
                msg["To"] = recipient
                msg["Subject"] = subject
                msg["Message-ID"] = message_id
                msg.set_content(body)

                try:
                    smtp.send_message(msg)
                except Exception:
                    # Release claim cleanly if SMTP delivery fails before completing
                    self._leads.update_fields(lead_key, {"status": "Not Sent"})
                    raise

                now_dt = datetime.now(timezone.utc)
                now_iso = now_dt.isoformat()
                day3 = (now_dt + timedelta(days=3)).strftime("%Y-%m-%d")
                day7 = (now_dt + timedelta(days=7)).strftime("%Y-%m-%d")

                self._sent.record_sent({
                    "message_id": message_id,
                    "lead_key": lead_key,
                    "batch": claimed["batch"],
                    "business": claimed.get("name", ""),
                    "recipient": recipient,
                    "subject": subject,
                    "sent_at": now_iso,
                    "replied_at": None,
                    "source": "fastapi_mvc",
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
                    },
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
            "batch": batch,
            "dry_run": False,
            "sent_count": sent_count,
            "skipped_count": skipped_count,
            "items": items,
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
            inbox.select("INBOX", readonly=True)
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

                    # Do NOT count bounce DSNs as human replies even when In-Reply-To matches
                    if "mailer-daemon" in from_hdr.lower() or "delivery status notification" in subj_hdr.lower():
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

        return {
            "checked_inbox_messages": len(uids),
            "pending_sent_count": len(pending),
            "new_replies_found": len(found),
            "bounces_seen": len(bounces),
            "replies": list(found.values()),
            "bounces": bounces,
        }

    def list_due_followups(self, after_days: int = 3) -> dict[str, Any]:
        """List unreplied sent emails at least `after_days` old (parity with gmail_outreach.py)."""
        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(days=after_days)
        due = []
        for row in self._sent.list_pending_replies():
            try:
                sent_at = _parse_utc_iso(row["sent_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if sent_at <= cutoff:
                due.append({
                    "message_id": row["message_id"],
                    "lead_key": row.get("lead_key", ""),
                    "business": row.get("business", ""),
                    "recipient": row.get("recipient", ""),
                    "subject": row.get("subject", ""),
                    "sent_at": row.get("sent_at", ""),
                    "age_days": (now_utc - sent_at).days,
                })
        due.sort(key=lambda item: item["sent_at"])
        return {"after_days": after_days, "due_count": len(due), "items": due}
