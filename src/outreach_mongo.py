"""Send outreach batches from MongoDB and sync Gmail IMAP replies back to MongoDB.

Usage:
  python src/outreach_mongo.py send --batch local_smb_batch2 --limit 10 [--signature Siva] [--dry-run]
  python src/outreach_mongo.py check
  python src/outreach_mongo.py status
"""

import argparse
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import make_msgid, parsedate_to_datetime
import imaplib
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import time
import urllib.parse
from pymongo import MongoClient

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT_DIR / ".env"
DB_NAME = "freelance_outreach"
SEND_DELAY_SECONDS = 3


def load_env():
    if not ENV_FILE.exists():
        return
    for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        os.environ.setdefault(k, v)


def get_mongo_db():
    load_env()
    uri = os.environ.get("MONGO_STRING", "").strip()
    if not uri:
        raise ValueError(f"MONGO_STRING is not set in {ENV_FILE}")
    scheme, rest = uri.split("://", 1)
    if "@" not in rest.split("/", 1)[0]:
        user = os.environ.get("MONGO_USER", "").strip()
        pwd = os.environ.get("MONGO_PASSWORD", "").strip()
        uri = f"{scheme}://{urllib.parse.quote_plus(user)}:{urllib.parse.quote_plus(pwd)}@{rest}"
    client = MongoClient(uri, serverSelectionTimeoutMS=15000)
    return client, client[DB_NAME]


def get_gmail_creds():
    load_env()
    addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    pwd = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not addr or not pwd:
        raise ValueError(f"GMAIL_ADDRESS and GMAIL_APP_PASSWORD must be set in {ENV_FILE}")
    return addr, pwd


def is_safe_email(email_addr, email_status=""):
    e = (email_addr or "").strip().lower()
    st = (email_status or "").lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", e):
        return False, "invalid email format"
    if "compliance" in e or "compliance only" in st:
        return False, "compliance-only address"
    if "sbdfintess" in e:
        return False, "flagged possible typo (sbdfintess)"
    return True, ""


def cmd_send(args):
    addr, pwd = get_gmail_creds()
    client, db = get_mongo_db()
    try:
        query = {
            "batch": args.batch,
            "email": {"$ne": ""},
            "email_body": {"$ne": ""},
            "status": "Not Sent",
        }
        docs = list(db.leads.find(query).sort("rank", 1))
        eligible = []
        skipped = []
        for doc in docs:
            ok, reason = is_safe_email(doc.get("email"), doc.get("email_status"))
            if not ok:
                skipped.append((doc["lead_key"], doc.get("email"), reason))
                continue
            eligible.append(doc)
        if args.limit:
            eligible = eligible[: args.limit]

        print(f"Batch '{args.batch}': {len(eligible)} eligible, {len(skipped)} skipped")
        for lk, em, rsn in skipped:
            print(f"  SKIP {lk} ({em}): {rsn}")

        if not eligible:
            return 0

        if args.dry_run:
            for doc in eligible:
                body = doc["email_body"].replace("[Your Name]", args.signature)
                print(f"  DRY-RUN {doc['lead_key']} -> {doc['email']} | {doc['email_subject']} ({len(body.split())} words)")
            return 0

        context = ssl.create_default_context()
        sent_count = 0
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as smtp:
            smtp.login(addr, pwd)
            for i, doc in enumerate(eligible):
                recipient = doc["email"].strip()
                subject = doc["email_subject"].strip()
                body = doc["email_body"].replace("[Your Name]", args.signature).strip()
                message_id = make_msgid()

                msg = EmailMessage()
                msg["From"] = addr
                msg["To"] = recipient
                msg["Subject"] = subject
                msg["Message-ID"] = message_id
                msg.set_content(body)

                smtp.send_message(msg)
                now_iso = datetime.now(timezone.utc).isoformat()
                day3 = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%d")
                day7 = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%d")

                db.sent_mail.update_one(
                    {"message_id": message_id},
                    {
                        "$set": {
                            "message_id": message_id,
                            "lead_key": doc["lead_key"],
                            "batch": doc["batch"],
                            "business": doc["name"],
                            "recipient": recipient,
                            "subject": subject,
                            "sent_at": now_iso,
                            "replied_at": None,
                            "source": "outreach_mongo.py",
                        }
                    },
                    upsert=True,
                )
                db.leads.update_one(
                    {"lead_key": doc["lead_key"]},
                    {
                        "$set": {
                            "status": "Sent",
                            "message_id": message_id,
                            "send_date": now_iso[:10],
                            "sent_at": now_iso,
                            "day3_followup": day3,
                            "day7_followup": day7,
                        }
                    },
                )
                sent_count += 1
                print(f"  SENT [{sent_count}/{len(eligible)}] {doc['lead_key']} -> {recipient} | {message_id}")
                if i < len(eligible) - 1:
                    time.sleep(SEND_DELAY_SECONDS)

        print(f"Done. Sent {sent_count} email(s) and updated MongoDB.")
        return 0
    finally:
        client.close()


def cmd_check(_args):
    addr, pwd = get_gmail_creds()
    client, db = get_mongo_db()
    try:
        pending = list(db.sent_mail.find({"replied_at": None}))
        if not pending:
            print("No sent messages are awaiting replies.")
            return 0

        earliest = min(datetime.fromisoformat(r["sent_at"]) for r in pending)
        since = (earliest - timedelta(days=1)).strftime("%d-%b-%Y")
        context = ssl.create_default_context()
        found = {}
        bounces = []

        with imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=context, timeout=30) as inbox:
            inbox.login(addr, pwd)
            inbox.select("INBOX", readonly=True)
            status, data = inbox.uid("search", None, "SINCE", since)
            if status != "OK":
                raise imaplib.IMAP4.error("Could not search Gmail INBOX.")

            uids = data[0].split() if data and data[0] else []
            print(f"Checking {len(uids)} inbox message(s) since {since} against {len(pending)} sent email(s)...")

            for uid in uids:
                status, fetched = inbox.uid(
                    "fetch",
                    uid,
                    "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE IN-REPLY-TO REFERENCES)])",
                )
                if status != "OK":
                    continue
                raw_headers = next(
                    (p[1] for p in fetched if isinstance(p, tuple) and isinstance(p[1], bytes)),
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
                    bounces.append((reply_date.astimezone(timezone.utc).isoformat(), from_hdr, subj_hdr))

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
                            "subject": row.get("subject"),
                        }

        for mid, info in found.items():
            db.sent_mail.update_one(
                {"message_id": mid},
                {
                    "$set": {
                        "replied_at": info["replied_at"],
                        "reply_from": info["reply_from"],
                        "reply_subject": info["reply_subject"],
                    }
                },
            )
            if info.get("lead_key"):
                db.leads.update_one(
                    {"lead_key": info["lead_key"]},
                    {
                        "$set": {
                            "status": "Replied",
                            "replied_at": info["replied_at"],
                            "reply_notes": f"Reply from {info['reply_from']} ({info['reply_subject']})",
                        }
                    },
                )

        print(f"New replies found: {len(found)}")
        for info in found.values():
            print(f"  REPLY: {info['recipient']} | {info['reply_subject']} | at {info['replied_at']}")
        if bounces:
            print(f"Bounce/delivery alerts seen since {since}: {len(bounces)}")
            for dt, fr, sb in bounces:
                print(f"  BOUNCE: {dt} | {fr} | {sb}")
        return 0
    finally:
        client.close()


def cmd_status(_args):
    client, db = get_mongo_db()
    try:
        print("=== MongoDB sent_mail summary ===")
        total_sent = db.sent_mail.count_documents({})
        replied = db.sent_mail.count_documents({"replied_at": {"$ne": None}})
        print(f"Total sent: {total_sent} | Replied: {replied} | Awaiting: {total_sent - replied}")
        print("\n=== Leads by status ===")
        for row in db.leads.aggregate([{"$group": {"_id": "$status", "count": {"$sum": 1}}}, {"$sort": {"_id": 1}}]):
            print(f"  {row['_id']}: {row['count']}")
        return 0
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description="MongoDB-backed Gmail outreach sender and reply checker.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_send = sub.add_parser("send", help="Send Not Sent leads from a MongoDB batch")
    p_send.add_argument("--batch", required=True)
    p_send.add_argument("--limit", type=int, default=10)
    p_send.add_argument("--signature", default="Siva")
    p_send.add_argument("--dry-run", action="store_true")

    sub.add_parser("check", help="Check Gmail INBOX for replies and update MongoDB")
    sub.add_parser("status", help="Show MongoDB outreach status summary")

    args = parser.parse_args()
    try:
        if args.command == "send":
            return cmd_send(args)
        if args.command == "check":
            return cmd_check(args)
        return cmd_status(args)
    except (imaplib.IMAP4.error, smtplib.SMTPException, OSError, ValueError) as error:
        print("Error:", error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
