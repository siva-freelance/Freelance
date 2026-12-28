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
import sqlite3
import ssl
import sys


DEFAULT_DB = Path.home() / ".gmail_outreach.sqlite3"
ENV_FILE = (
    Path(__file__).with_name(".env")
    if Path(__file__).with_name(".env").exists()
    else Path(__file__).resolve().parent.parent / ".env"
)


def load_env_file():
    if not ENV_FILE.exists():
        return

    for line_number, raw_line in enumerate(ENV_FILE.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(f"Invalid entry in {ENV_FILE.name} on line {line_number}.")

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not key.replace("_", "").isalnum():
            raise ValueError(f"Invalid key in {ENV_FILE.name} on line {line_number}.")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            value = value.split("#", 1)[0].rstrip()
        os.environ.setdefault(key, value)


def open_db(path):
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS sent_mail (
            id INTEGER PRIMARY KEY,
            message_id TEXT NOT NULL UNIQUE,
            recipient TEXT NOT NULL,
            subject TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            replied_at TEXT
        )
        """
    )
    return db


def credentials():
    load_env_file()
    address = os.environ.get("GMAIL_ADDRESS", "").strip()
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not address or not app_password:
        raise ValueError(
            f"Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in {ENV_FILE}, or in your environment. "
            "Use a Google App Password, not your regular Google password."
        )
    return address, app_password


def send_message(db, recipient, subject, body):
    address, app_password = credentials()
    message_id = make_msgid()
    message = EmailMessage()
    message["From"] = address
    message["To"] = recipient
    message["Subject"] = subject
    message["Message-ID"] = message_id
    message.set_content(body)

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as smtp:
        smtp.login(address, app_password)
        smtp.send_message(message)

    db.execute(
        "INSERT INTO sent_mail (message_id, recipient, subject, sent_at) VALUES (?, ?, ?, ?)",
        (message_id, recipient, subject, datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    print("Sent and recorded message ID:", message_id)


def check_replies(db):
    address, app_password = credentials()
    pending = db.execute(
        "SELECT id, message_id, recipient, subject, sent_at FROM sent_mail WHERE replied_at IS NULL"
    ).fetchall()
    if not pending:
        print("No messages are awaiting replies.")
        return

    earliest = min(datetime.fromisoformat(row[4]) for row in pending)
    since = (earliest - timedelta(days=1)).strftime("%d-%b-%Y")
    context = ssl.create_default_context()
    found = {}

    with imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=context, timeout=30) as inbox:
        inbox.login(address, app_password)
        inbox.select("INBOX", readonly=True)
        status, data = inbox.uid("search", None, "SINCE", since)
        if status != "OK":
            raise imaplib.IMAP4.error("Could not search the Gmail inbox.")

        for uid in data[0].split():
            status, fetched = inbox.uid(
                "fetch",
                uid,
                "(BODY.PEEK[HEADER.FIELDS (DATE IN-REPLY-TO REFERENCES)])",
            )
            if status != "OK":
                continue
            raw_headers = next(
                (part[1] for part in fetched if isinstance(part, tuple) and isinstance(part[1], bytes)),
                None,
            )
            if raw_headers is None:
                continue

            reply = BytesParser(policy=policy.default).parsebytes(raw_headers)
            try:
                reply_date = parsedate_to_datetime(str(reply.get("Date", "")))
            except (TypeError, ValueError):
                continue
            if reply_date is None:
                continue
            if reply_date.tzinfo is None:
                reply_date = reply_date.replace(tzinfo=timezone.utc)

            references = " ".join(
                str(reply.get(header, "")) for header in ("In-Reply-To", "References")
            )
            referenced_ids = set(re.findall(r"<[^>]+>", references))

            for row in pending:
                sent_at = datetime.fromisoformat(row[4])
                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=timezone.utc)
                if reply_date <= sent_at:
                    continue
                if row[1] in referenced_ids:
                    found[row[0]] = reply_date.astimezone(timezone.utc).isoformat()

    for row_id, replied_at in found.items():
        db.execute("UPDATE sent_mail SET replied_at = ? WHERE id = ?", (replied_at, row_id))
    db.commit()
    print("New replies found:", len(found))
    for row in pending:
        if row[0] in found:
            print("Reply:", row[2], "|", row[3])


def list_followups(db, after_days):
    cutoff = datetime.now(timezone.utc) - timedelta(days=after_days)
    rows = db.execute(
        "SELECT id, recipient, subject, sent_at FROM sent_mail WHERE replied_at IS NULL ORDER BY sent_at"
    ).fetchall()
    due = []
    for row in rows:
        sent_at = datetime.fromisoformat(row[3])
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=timezone.utc)
        if sent_at <= cutoff:
            due.append((row, (datetime.now(timezone.utc) - sent_at).days))

    if not due:
        print("No unreplied messages are at least", after_days, "days old.")
        return
    print("Manual follow-up reminders (no follow-up email was sent):")
    for row, age_days in due:
        print("ID:", row[0], "|", age_days, "days |", row[1], "|", row[2])


def read_body(args):
    if args.body_file:
        return Path(args.body_file).read_text(encoding="utf-8")
    return args.body


def main():
    parser = argparse.ArgumentParser(
        description="Send a Gmail message, check for replies, or list manual follow-up reminders."
    )
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite tracking database")
    commands = parser.add_subparsers(dest="command", required=True)

    send = commands.add_parser("send", help="Send and track one email")
    send.add_argument("--to", required=True, help="Recipient email address")
    send.add_argument("--subject", required=True)
    body = send.add_mutually_exclusive_group(required=True)
    body.add_argument("--body", help="Message text")
    body.add_argument("--body-file", help="UTF-8 text file containing the message")

    commands.add_parser("check", help="Check the Gmail inbox for replies")
    followups = commands.add_parser("followups", help="List unreplied messages due for manual follow-up")
    followups.add_argument("--after-days", type=int, default=3, help="Minimum message age (default: 3)")

    args = parser.parse_args()
    if args.command == "followups" and args.after_days < 1:
        parser.error("--after-days must be at least 1")
    if args.command == "send" and not args.to.strip():
        parser.error("--to cannot be empty")

    try:
        with open_db(args.db) as db:
            if args.command == "send":
                send_message(db, args.to.strip(), args.subject, read_body(args))
            elif args.command == "check":
                check_replies(db)
            else:
                list_followups(db, args.after_days)
    except (imaplib.IMAP4.error, smtplib.SMTPException, OSError, ValueError) as error:
        print("Error:", error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
