"""Generate tailored PeoplePerHour proposal drafts from freelance_clients.sqlite3.

PeoplePerHour listings do not include client email addresses (messaging stays on-platform),
so this tool generates review-ready proposal drafts instead of emailing clients directly.

Usage:
  python src/pph_proposal_generator.py --db src/freelance_clients.sqlite3
  python src/pph_proposal_generator.py --db src/freelance_clients.sqlite3 --watch --interval-minutes 5
  python src/pph_proposal_generator.py --db src/freelance_clients.sqlite3 --sync-mongo
"""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import urllib.parse

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT_DIR / ".env"
MONGO_DB_NAME = "freelance_outreach"

SKIP_TERMS = re.compile(
    r"\b(?:hacked|malware|compromised|beta test|uk-based|uk only|resident in the uk|"
    r"cant log in|can't log in|reset password)\b",
    re.IGNORECASE,
)

TECH_SIGNALS = [
    ("next.js", "Next.js"),
    ("react", "React"),
    ("typescript", "TypeScript"),
    ("tailwind", "Tailwind CSS"),
    ("supabase", "Supabase"),
    ("postgresql", "PostgreSQL"),
    ("node.js", "Node.js"),
    ("python", "Python"),
    ("fastapi", "FastAPI"),
    ("rest api", "REST APIs"),
    ("wordpress", "WordPress"),
    ("woocommerce", "WooCommerce"),
    ("hostinger", "Hostinger"),
    ("seo", "SEO"),
    ("ai search", "AI search optimization"),
    ("123 reg", "DNS / domain deployment"),
    ("admin dashboard", "admin dashboards"),
    ("e-commerce", "e-commerce flows"),
    ("android", "mobile app MVP planning"),
]

# Rough conservative INR/USD/GBP/EUR conversion solely for ranking priority
FX_TO_USD = {"USD": 1.0, "GBP": 1.27, "EUR": 1.08}


def parse_budget_usd(budget_text):
    if not budget_text:
        return 0.0
    m = re.match(r"([A-Z]{3})\s*([0-9]+(?:\.[0-9]+)?)", budget_text.strip())
    if not m:
        return 0.0
    currency, amount = m.group(1), float(m.group(2))
    return amount * FX_TO_USD.get(currency, 1.0)


def extract_stack(text):
    low = text.lower()
    found = []
    for needle, label in TECH_SIGNALS:
        if needle in low and label not in found:
            found.append(label)
    return found[:5]


def score_project(row):
    text = f"{row['title']} {row['description']}"
    budget_usd = parse_budget_usd(row["budget"])
    try:
        proposals = int(str(row["proposal_count"]).strip() or 0)
    except ValueError:
        proposals = 0

    if SKIP_TERMS.search(text):
        return "skip", 0, "Security/location-gated or low-fit brief"
    if budget_usd < 150:
        return "skip", 10, f"Low budget ({row['budget']})"
    if "pharmacy" in text.lower() and "ios" in text.lower() and budget_usd < 1000:
        return "skip", 15, f"Scope far exceeds budget ({row['budget']} for web + iOS/Android pharmacy)"

    score = 40
    if budget_usd >= 1000:
        score += 30
    elif budget_usd >= 500:
        score += 20
    else:
        score += 10

    stack = extract_stack(text)
    score += min(len(stack) * 6, 24)
    if proposals < 60:
        score += 10
    elif proposals > 100:
        score -= 5

    tier = "high" if score >= 75 else "medium"
    reason = f"Budget ~${budget_usd:.0f} | {proposals} proposals | Stack: {', '.join(stack) or 'general web'}"
    return tier, score, reason


def build_proposal(row, signature="Siva"):
    title = row["title"].strip()
    desc = row["description"].strip()
    budget = row["budget"].strip() or "your budget"
    stack = extract_stack(f"{title} {desc}")
    stack_line = ", ".join(stack) if stack else "clean, responsive web engineering"
    low = f"{title} {desc}".lower()

    if "wordpress" in low and ("migration" in low or "hostinger" in low):
        approach = (
            "I'll start by auditing every existing page, URL slug, meta tag, and redirect before touching production, "
            "rebuild the layout cleanly on WordPress inside Hostinger, and add structured schema/SEO markup so "
            "rankings and AI-search visibility carry over cleanly."
        )
        question = "Could you share the current domain URL so I can list the page count and redirect map first?"
    elif "copy" in low and "woocommerce" in low:
        approach = (
            "I'll migrate the artwork listings and images into a clean WordPress + WooCommerce setup under hosting "
            "you own directly, keep your existing domain intact, and hand over full admin logins and documentation "
            "so you're never locked into a third-party designer again."
        )
        question = "Do you currently have registrar/DNS login access for the domain?"
    elif "android" in low and "ios" in low and "admin dashboard" in low:
        approach = (
            "Because a full native iOS + Android build plus web admin dashboard is tight at "
            f"{budget}, I recommend starting with a clear Phase 1 cross-platform app + web admin MVP focused on "
            "your core membership/permission workflows, then phasing optional extras cleanly."
        )
        question = "Which 2–3 member actions matter most for launch day?"
    elif "e-commerce" in low and "next.js" in low:
        approach = (
            "I can build this cleanly with Next.js, TypeScript, Tailwind CSS, PostgreSQL, and Supabase—covering "
            "search, cart/checkout, role-based auth, and the admin sales dashboard—with modular architecture and "
            "tested end-to-end flows before handover."
        )
        question = "Which payment provider (e.g., Stripe) and shipping regions should we wire up first?"
    else:
        approach = (
            f"My focus for this build is practical, maintainable delivery using {stack_line}—breaking scope into "
            "clear milestones with working previews so you can verify progress early."
        )
        question = "Could you share your target launch date and the top 2 deliverables for Milestone 1?"

    return (
        f"Hi,\n\n"
        f"I read through your brief for \"{title}\". {approach}\n\n"
        f"Estimated approach: fixed milestones aligned with {budget}, clean source code/admin handover, "
        f"and direct communication throughout.\n\n"
        f"{question}\n\n"
        f"Best,\n{signature}"
    )


def load_env():
    if not ENV_FILE.exists():
        return
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


def sync_to_mongo(proposals):
    from pymongo import MongoClient, UpdateOne

    load_env()
    uri = os.environ.get("MONGO_STRING", "").strip()
    if not uri:
        print("Skipping MongoDB sync: MONGO_STRING not set.", file=sys.stderr)
        return
    scheme, rest = uri.split("://", 1)
    if "@" not in rest.split("/", 1)[0]:
        user = os.environ.get("MONGO_USER", "").strip()
        pwd = os.environ.get("MONGO_PASSWORD", "").strip()
        uri = f"{scheme}://{urllib.parse.quote_plus(user)}:{urllib.parse.quote_plus(pwd)}@{rest}"

    client = MongoClient(uri, serverSelectionTimeoutMS=15000)
    try:
        col = client[MONGO_DB_NAME]["pph_proposals"]
        col.create_index("project_url", unique=True)
        ops = [
            UpdateOne(
                {"project_url": p["project_url"]},
                {"$set": {**p, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}},
                upsert=True,
            )
            for p in proposals
        ]
        if ops:
            col.bulk_write(ops)
        print(f"Synced {len(ops)} proposal record(s) to MongoDB ({MONGO_DB_NAME}.pph_proposals).")
    finally:
        client.close()


def write_markdown(path, proposals):
    lines = [
        f"# PeoplePerHour Proposal Drafts — {datetime.now().date().isoformat()}",
        "",
        "PeoplePerHour does not expose client emails—review each draft below and submit on-platform.",
        "",
    ]
    actionable = [p for p in proposals if p["tier"] != "skip"]
    skipped = [p for p in proposals if p["tier"] == "skip"]

    lines.append(f"## Actionable Proposals ({len(actionable)})")
    lines.append("")
    for i, p in enumerate(actionable, 1):
        lines.extend([
            f"### {i}. [{p['tier'].upper()} | Score {p['score']}] {p['title']}",
            f"- **Budget:** {p['budget']} | **Proposals:** {p['proposal_count']} | **Country:** {p['country']}",
            f"- **Reason:** {p['reason']}",
            f"- **Project URL:** {p['project_url']}",
            "",
            "```text",
            p["proposal_body"],
            "```",
            "",
        ])

    if skipped:
        lines.append(f"## Skipped ({len(skipped)})")
        lines.append("")
        for p in skipped:
            lines.append(f"- **{p['title']}** ({p['budget']}, {p['proposal_count']} props) — {p['reason']}")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")


def run_once(db_path, signature, output_path, do_mongo):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pph_proposals (
                project_url TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                country TEXT NOT NULL,
                budget TEXT NOT NULL,
                proposal_count TEXT NOT NULL,
                tier TEXT NOT NULL,
                score INTEGER NOT NULL,
                reason TEXT NOT NULL,
                proposal_body TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft',
                generated_at TEXT NOT NULL
            )
            """
        )
        rows = conn.execute(
            "SELECT * FROM freelance_projects WHERE project_type != 'outreach_lead' ORDER BY posted_at DESC"
        ).fetchall()
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        proposals = []
        new_drafts = 0

        existing = {
            r["project_url"]
            for r in conn.execute("SELECT project_url FROM pph_proposals").fetchall()
        }

        for row in rows:
            tier, score, reason = score_project(row)
            body = "" if tier == "skip" else build_proposal(row, signature=signature)
            rec = {
                "project_url": row["project_url"],
                "title": row["title"],
                "country": row["country"],
                "budget": row["budget"],
                "proposal_count": row["proposal_count"],
                "tier": tier,
                "score": score,
                "reason": reason,
                "proposal_body": body,
                "status": "skipped" if tier == "skip" else "draft",
                "generated_at": now_iso,
            }
            proposals.append(rec)
            if row["project_url"] not in existing and tier != "skip":
                new_drafts += 1
            conn.execute(
                """
                INSERT INTO pph_proposals (
                    project_url, title, country, budget, proposal_count,
                    tier, score, reason, proposal_body, status, generated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_url) DO UPDATE SET
                    title = excluded.title,
                    budget = excluded.budget,
                    proposal_count = excluded.proposal_count,
                    tier = excluded.tier,
                    score = excluded.score,
                    reason = excluded.reason,
                    proposal_body = excluded.proposal_body,
                    generated_at = excluded.generated_at
                """,
                (
                    rec["project_url"], rec["title"], rec["country"], rec["budget"],
                    str(rec["proposal_count"]), rec["tier"], rec["score"], rec["reason"],
                    rec["proposal_body"], rec["status"], rec["generated_at"],
                ),
            )
        conn.commit()
    finally:
        conn.close()

    proposals.sort(key=lambda x: (-x["score"], x["title"]))
    write_markdown(output_path, proposals)
    if do_mongo:
        sync_to_mongo(proposals)

    high = sum(1 for p in proposals if p["tier"] == "high")
    med = sum(1 for p in proposals if p["tier"] == "medium")
    skip = sum(1 for p in proposals if p["tier"] == "skip")
    print(f"Processed {len(proposals)} project(s): {high} high, {med} medium, {skip} skipped ({new_drafts} new draft(s)).")
    print(f"Saved drafts to: {output_path.resolve()} and pph_proposals table in {db_path.resolve()}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Generate PeoplePerHour proposal drafts from freelance_clients.sqlite3.")
    parser.add_argument("--db", type=Path, default=Path(__file__).with_name("freelance_clients.sqlite3"))
    parser.add_argument("--signature", default="Siva")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--sync-mongo", action="store_true")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval-minutes", type=int, default=5)
    args = parser.parse_args()

    out = args.output or Path(__file__).with_name(f"pph_proposals_{datetime.now().date().isoformat()}.md")
    if args.watch:
        try:
            while True:
                run_once(args.db, args.signature, out, args.sync_mongo)
                print(f"Next proposal check in {args.interval_minutes} minute(s). Press Ctrl+C to stop.")
                time.sleep(args.interval_minutes * 60)
        except KeyboardInterrupt:
            print("\nStopped.")
        return 0
    return run_once(args.db, args.signature, out, args.sync_mongo)


if __name__ == "__main__":
    sys.exit(main())
