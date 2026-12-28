"""Import lead markdown files from mdFiles/ into freelance_clients.sqlite3 and CSV.

Usage:
  python src/import_md_leads.py
  python src/import_md_leads.py --db src/freelance_clients.sqlite3 --csv src/freelance_clients_2026-12-28.csv
"""

import argparse
import csv
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
MD_DIR = ROOT_DIR / "mdFiles"
DEFAULT_DB = Path(__file__).with_name("freelance_clients.sqlite3")
DEFAULT_CSV = Path(__file__).with_name(f"freelance_clients_{datetime.now().date().isoformat()}.csv")

CSV_FIELDS = (
    "country",
    "city",
    "title",
    "project_type",
    "budget",
    "posted_at",
    "proposal_count",
    "project_url",
    "description",
)


def parse_local_batch_md(md_path, batch_name):
    """Parse Agent.md-style batch files (leads-batch2 / leads-batch3)."""
    text = md_path.read_text(encoding="utf-8")
    by_name = {}
    city = ""

    for line in text.splitlines():
        cm = re.match(r"^###\s+([A-Za-z]+)\s*\(", line)
        if cm:
            city = cm.group(1)
            continue

        # Batch 3 single-line format
        m3 = re.match(
            r"^\d+\.\s+\*\*(.+?)\*\*\s+—\s+(.+?)\s+\((.+?)\)\s+\|\s+`([^`]+)`\s+\|\s+([^—]+?)\s+—\s+\[source\]\((https?://[^)]+)\)",
            line,
        )
        if m3:
            name = m3.group(1).strip()
            by_name[name] = {
                "name": name,
                "category": m3.group(2).strip(),
                "area": m3.group(3).strip(),
                "city": city,
                "email": m3.group(4).strip(),
                "platform": m3.group(5).strip(),
                "source_url": m3.group(6).strip(),
            }

    # Batch 2 multi-line format fallback
    if not by_name:
        for m2 in re.finditer(
            r"(?m)^\d+\.\s+\*\*(.+?)\*\*\s+—\s+([^\n]+)\n"
            r"\s+- Email:\s*`([^`]+)`\n"
            r"\s+- Platform / Gap:\s*([^\n]+)\n"
            r"\s+- Source link:\s*(https?://\S+)",
            text,
        ):
            name = m2.group(1).strip()
            cat_loc = m2.group(2).strip()
            loc_m = re.search(r"\(([^)]+)\)\s*$", cat_loc)
            area = loc_m.group(1).strip() if loc_m else ""
            cat = re.sub(r"\s*\([^)]+\)\s*$", "", cat_loc).strip()
            by_name[name] = {
                "name": name,
                "category": cat,
                "area": area,
                "city": area.split(",")[-1].strip() if area else "",
                "email": m2.group(3).strip(),
                "platform": m2.group(4).strip(),
                "source_url": m2.group(5).strip(),
            }

    drafts = {}
    for md in re.finditer(
        r"### #\d+\s+(.+?)\s+\(`[^`]+`\)\s*\n\*\*Subject:\*\*\s*(.+?)\s*\n```text\n(.*?)\n```",
        text,
        re.S,
    ):
        drafts[md.group(1).strip()] = {
            "subject": md.group(2).strip(),
            "body": md.group(3).strip(),
        }

    records = []
    for rm in re.finditer(r"(?m)^\|\s*(\d+)\s*\|\s*\*\*(.+?)\*\*\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|", text):
        rank = int(rm.group(1))
        name = rm.group(2).strip()
        if name not in by_name:
            continue
        info = by_name[name]
        dr = drafts.get(name, {})
        records.append({
            "lead_key": f"{batch_name}:{rank}",
            "batch": batch_name,
            "rank": rank,
            "business": name,
            "country": "India",
            "city": rm.group(3).strip() or info["city"],
            "area": info["area"],
            "category": info["category"],
            "email": info["email"],
            "platform": info["platform"],
            "budget": "INR 8000-15000",
            "source_url": info["source_url"],
            "problem_1": rm.group(4).strip(),
            "problem_2": rm.group(5).strip(),
            "message_ready": "Y" if dr else "N",
            "email_subject": dr.get("subject", ""),
            "email_body": dr.get("body", ""),
            "status": "Not Sent",
        })
    return records


def parse_ai_startups_md(md_path):
    """Parse mdFiles/leads-ai-startups-2026-12-28.md."""
    text = md_path.read_text(encoding="utf-8")
    records = []

    for m in re.finditer(
        r"### (\d+)\.\s+(.+?)\s+\(`([^`]+)`\)\s+—\s+([^\n]+)\n"
        r"(?:.*?\n)*?"
        r"- \*\*Source:\*\*\s*(https?://\S+)\n"
        r"- \*\*Subject:\*\*\s*(.+?)\n"
        r"```text\n(.*?)\n```",
        text,
        re.S,
    ):
        rank = int(m.group(1))
        records.append({
            "lead_key": f"ai_startups_2026_12_28:{rank}",
            "batch": "ai_startups_2026_12_28",
            "rank": rank,
            "business": m.group(2).strip(),
            "country": "Global",
            "city": "Remote",
            "area": "Remote",
            "category": m.group(4).strip(),
            "email": m.group(3).strip(),
            "platform": "YC / Product Hunt",
            "budget": "USD 35/hr or 350-700 trial",
            "source_url": m.group(5).strip(),
            "problem_1": "Early-stage AI startup scaling backlog",
            "problem_2": "Verify live site & contact before sending (UNVERIFIED)",
            "message_ready": "Y",
            "email_subject": m.group(6).strip(),
            "email_body": m.group(7).strip(),
            "status": "Not Sent",
        })

    for line in text.splitlines():
        tm = re.match(
            r"^\|\s*(\d+)\s*\|\s*\*\*(.+?)\*\*\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*\[[^\]]+\]\((https?://[^)]+)\)",
            line,
        )
        if not tm:
            continue
        rank = int(tm.group(1))
        records.append({
            "lead_key": f"ai_startups_2026_12_28:{rank}",
            "batch": "ai_startups_2026_12_28",
            "rank": rank,
            "business": tm.group(2).strip(),
            "country": "Global",
            "city": "Remote",
            "area": tm.group(3).strip(),
            "category": tm.group(3).strip(),
            "email": "",
            "platform": "LinkedIn DM / YC",
            "budget": "USD 35/hr or 350-700 trial",
            "source_url": tm.group(5).strip(),
            "problem_1": f"Founder outreach target: {tm.group(4).strip()}",
            "problem_2": "LinkedIn DM required (no public email indexed)",
            "message_ready": "N",
            "email_subject": "",
            "email_body": "",
            "status": "Not Sent",
        })
    return records


def sync_all(db_path, csv_path, md_dir=MD_DIR):
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    posted_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    all_records = []
    batch_files = [
        ("leads-batch2-2026-12-28.md", lambda p: parse_local_batch_md(p, "local_smb_batch2")),
        ("leads-batch3-2026-12-28.md", lambda p: parse_local_batch_md(p, "local_smb_batch3")),
        ("leads-ai-startups-2026-12-28.md", parse_ai_startups_md),
    ]
    loaded_files = []
    for fname, parser in batch_files:
        fpath = md_dir / fname
        if fpath.exists():
            parsed = parser(fpath)
            all_records.extend(parsed)
            loaded_files.append((fname, len(parsed)))

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS freelance_projects (
                    project_url TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    city TEXT NOT NULL,
                    title TEXT NOT NULL,
                    project_type TEXT NOT NULL,
                    budget TEXT NOT NULL,
                    posted_at TEXT NOT NULL,
                    proposal_count TEXT NOT NULL,
                    description TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS local_outreach_leads (
                    lead_key TEXT PRIMARY KEY,
                    batch TEXT NOT NULL,
                    rank INTEGER NOT NULL,
                    business TEXT NOT NULL,
                    city TEXT NOT NULL,
                    area TEXT NOT NULL,
                    category TEXT NOT NULL,
                    email TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    problem_1 TEXT NOT NULL,
                    problem_2 TEXT NOT NULL,
                    message_ready TEXT NOT NULL,
                    email_subject TEXT NOT NULL,
                    email_body TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'Not Sent',
                    imported_at TEXT NOT NULL
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO local_outreach_leads (
                    lead_key, batch, rank, business, city, area, category, email,
                    platform, source_url, problem_1, problem_2, message_ready,
                    email_subject, email_body, status, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lead_key) DO UPDATE SET
                    business = excluded.business,
                    city = excluded.city,
                    area = excluded.area,
                    category = excluded.category,
                    email = excluded.email,
                    platform = excluded.platform,
                    source_url = excluded.source_url,
                    problem_1 = excluded.problem_1,
                    problem_2 = excluded.problem_2,
                    message_ready = excluded.message_ready,
                    email_subject = excluded.email_subject,
                    email_body = excluded.email_body,
                    imported_at = excluded.imported_at
                """,
                [
                    (
                        r["lead_key"], r["batch"], r["rank"], r["business"], r["city"],
                        r["area"], r["category"], r["email"], r["platform"], r["source_url"],
                        r["problem_1"], r["problem_2"], r["message_ready"], r["email_subject"],
                        r["email_body"], r["status"], now_iso,
                    )
                    for r in all_records
                ],
            )
            conn.executemany(
                """
                INSERT INTO freelance_projects (
                    project_url, country, city, title, project_type, budget,
                    posted_at, proposal_count, description, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_url) DO UPDATE SET
                    country = excluded.country,
                    city = excluded.city,
                    title = excluded.title,
                    project_type = excluded.project_type,
                    budget = excluded.budget,
                    description = excluded.description,
                    last_seen_at = excluded.last_seen_at
                """,
                [
                    (
                        r["source_url"],
                        r["country"],
                        r["city"],
                        f"{r['business']} ({r['category']})",
                        "outreach_lead",
                        r["budget"],
                        posted_at,
                        "0",
                        (
                            f"Batch: {r['batch']} | Area: {r['area']} | Email: {r['email']} | "
                            f"Platform: {r['platform']} | Gap: {r['problem_1']} | Note: {r['problem_2']}"
                            + (f" | Draft Subject: {r['email_subject']}" if r["email_subject"] else "")
                        ),
                        now_iso,
                        now_iso,
                    )
                    for r in all_records
                ],
            )

        # Write unified CSV from freelance_projects (keeps PPH + all imported md leads in sync)
        conn.row_factory = sqlite3.Row
        db_rows = conn.execute(
            """
            SELECT country, city, title, project_type, budget, posted_at,
                   proposal_count, project_url, description
            FROM freelance_projects
            ORDER BY project_type = 'outreach_lead', posted_at DESC
            """
        ).fetchall()
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()
            for r in db_rows:
                writer.writerow(dict(r))

        total_ol = conn.execute("SELECT COUNT(*) FROM local_outreach_leads").fetchone()[0]
        ready_ol = conn.execute("SELECT COUNT(*) FROM local_outreach_leads WHERE message_ready = 'Y'").fetchone()[0]
    finally:
        conn.close()

    print("Loaded markdown files:")
    for fname, count in loaded_files:
        print(f"  {fname}: {count} lead(s)")
    print(f"SQLite updated: freelance_projects={len(db_rows)}, local_outreach_leads={total_ol} ({ready_ol} drafts ready)")
    print(f"CSV updated: {len(db_rows)} row(s) -> {csv_path.resolve()}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Import mdFiles lead batches into SQLite and CSV.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--md-dir", type=Path, default=MD_DIR)
    args = parser.parse_args()
    return sync_all(args.db, args.csv, args.md_dir)


if __name__ == "__main__":
    sys.exit(main())
