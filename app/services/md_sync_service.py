"""Markdown batch ingestion directly into MongoDB without intermediate CSV files."""

from datetime import datetime, timezone
import logging
from pathlib import Path
import re
from typing import Any

from pydantic import ValidationError

from app.models.dtos import LeadCreateDTO, is_safe_http_url, normalize_template_placeholders
from app.models.repositories import LeadRepository
from app.services.correlation import log_event

logger = logging.getLogger("freelance_mvc")


def _validate_md_doc(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Validate MD-parsed lead fields through LeadCreateDTO to enforce URL and CRLF invariants."""
    link = raw.get("website_or_link", "")
    safe_link = link if is_safe_http_url(link) else ""
    try:
        dto = LeadCreateDTO(
            lead_key=raw["lead_key"],
            batch=raw["batch"],
            segment=raw.get("segment", ""),
            rank=raw.get("rank", 0),
            name=raw["name"],
            location=raw.get("location", ""),
            category=raw.get("category", ""),
            channel=raw.get("channel", "Email"),
            email=raw.get("email", ""),
            email_status=raw.get("email_status", ""),
            phone_or_social=raw.get("phone_or_social", ""),
            website_or_link=safe_link,
            problems=list(raw.get("problems") or []),
            email_subject=raw.get("email_subject", ""),
            email_body=normalize_template_placeholders(raw.get("email_body", "")),
            offer_anchor=raw.get("offer_anchor", ""),
            next_step=raw.get("next_step", ""),
        )
    except ValidationError:
        return None
    return {
        **dto.model_dump(),
        "presence_label": raw.get("presence_label", ""),
        "message_ready": raw.get("message_ready", "N"),
        "status": "Not Sent",
        "raw_source": raw.get("raw_source", ""),
        "imported_at": raw.get("imported_at", ""),
    }


def _parse_local_batch_md(md_path: Path, batch_name: str, now_iso: str) -> list[dict[str, Any]]:
    text = md_path.read_text(encoding="utf-8")
    by_name: dict[str, dict[str, str]] = {}
    city = ""

    for line in text.splitlines():
        cm = re.match(r"^###\s+([A-Za-z]+)\s*\(", line)
        if cm:
            city = cm.group(1)
            continue
        m3 = re.match(
            r"^\d+\.\s+\*\*(.+?)\*\*\s+—\s+(.+?)\s+\((.+?)\)\s+\|\s+`([^`]+)`\s+\|\s+([^—]+?)\s+—\s+\[source\]\((https?://[^)]+)\)",
            line,
        )
        if m3:
            name = m3.group(1).strip()
            by_name[name] = {
                "category": m3.group(2).strip(),
                "area": m3.group(3).strip(),
                "city": city,
                "email": m3.group(4).strip(),
                "platform": m3.group(5).strip(),
                "source_url": m3.group(6).strip(),
            }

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
                "category": cat,
                "area": area,
                "city": area.split(",")[-1].strip() if area else "",
                "email": m2.group(3).strip(),
                "platform": m2.group(4).strip(),
                "source_url": m2.group(5).strip(),
            }

    drafts: dict[str, dict[str, str]] = {}
    for md in re.finditer(
        r"### #\d+\s+(.+?)\s+\(`[^`]+`\)\s*\n\*\*Subject:\*\*\s*(.+?)\s*\n```text\n([\s\S]*?)\n```",
        text,
    ):
        drafts[md.group(1).strip()] = {"subject": md.group(2).strip(), "body": md.group(3).strip()}

    docs: list[dict[str, Any]] = []
    seen_ranks: set[int] = set()
    for rm in re.finditer(r"(?m)^\|\s*(\d+)\s*\|\s*\*\*(.+?)\*\*\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|", text):
        rank = int(rm.group(1))
        name = rm.group(2).strip()
        if rank in seen_ranks or name not in by_name:
            continue
        seen_ranks.add(rank)
        info = by_name[name]
        dr = drafts.get(name, {})
        validated = _validate_md_doc({
            "lead_key": f"{batch_name}:{rank}",
            "batch": batch_name,
            "segment": "Local India SMB",
            "rank": rank,
            "name": name,
            "location": info["area"] or rm.group(3).strip(),
            "category": info["category"],
            "channel": "Email",
            "email": info["email"],
            "email_status": "Email Found",
            "presence_label": info["platform"],
            "website_or_link": info["source_url"],
            "problems": [rm.group(4).strip(), rm.group(5).strip()],
            "message_ready": "Y" if dr else "N",
            "email_subject": dr.get("subject", ""),
            "email_body": dr.get("body", ""),
            "offer_anchor": "₹8,000–15,000 (5-day landing page)",
            "next_step": "Verify live link then send" if dr else "Verify live link then draft email",
            "raw_source": f"mdFiles/{md_path.name}",
            "imported_at": now_iso,
        })
        if validated:
            docs.append(validated)
    return docs


def _parse_ai_startups_md(md_path: Path, now_iso: str) -> list[dict[str, Any]]:
    """Parse AI startup lead sections in O(n) time without nested-quantifier ReDoS patterns."""
    text = md_path.read_text(encoding="utf-8")
    docs: list[dict[str, Any]] = []

    for section in re.split(r"(?m)^(?=###\s+)", text):
        m_hdr = re.match(r"^### (\d+)\.\s+(.+?)\s+\(`([^`]+)`\)\s+—\s+([^\n]+)", section)
        if not m_hdr:
            continue
        m_src = re.search(r"(?m)^- \*\*Source:\*\*\s*(\S+)", section)
        m_sub = re.search(r"(?m)^- \*\*Subject:\*\*\s*(.+)", section)
        m_txt = re.search(r"```text\r?\n([\s\S]*?)\r?\n```", section)
        if not (m_src and m_sub and m_txt):
            continue

        rank = int(m_hdr.group(1))
        validated = _validate_md_doc({
            "lead_key": f"ai_startups_2026_12_28:{rank}",
            "batch": "ai_startups_2026_12_28",
            "segment": "Foreign / AI Startup",
            "rank": rank,
            "name": m_hdr.group(2).strip(),
            "location": "Remote / Global",
            "category": m_hdr.group(4).strip(),
            "channel": "Email",
            "email": m_hdr.group(3).strip(),
            "email_status": "Direct Founder / Team Email",
            "website_or_link": m_src.group(1).strip(),
            "problems": [],
            "message_ready": "Y",
            "email_subject": m_sub.group(1).strip(),
            "email_body": m_txt.group(1).strip(),
            "offer_anchor": "$35/hr or $350–700 trial",
            "next_step": "Verify live site/founder, then send",
            "raw_source": f"mdFiles/{md_path.name}",
            "imported_at": now_iso,
        })
        if validated:
            docs.append(validated)

    for line in text.splitlines():
        tm = re.match(
            r"^\|\s*(\d+)\s*\|\s*\*\*(.+?)\*\*\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*\[[^\]]+\]\(([^)]+)\)",
            line,
        )
        if not tm:
            continue
        rank = int(tm.group(1))
        validated = _validate_md_doc({
            "lead_key": f"ai_startups_2026_12_28:{rank}",
            "batch": "ai_startups_2026_12_28",
            "segment": "Foreign / AI Startup",
            "rank": rank,
            "name": tm.group(2).strip(),
            "location": "Remote / Global",
            "category": tm.group(3).strip(),
            "channel": "LinkedIn DM",
            "email": "",
            "email_status": "Founder LinkedIn DM",
            "phone_or_social": tm.group(4).strip(),
            "website_or_link": tm.group(5).strip(),
            "problems": [],
            "message_ready": "N",
            "email_subject": "",
            "email_body": "",
            "offer_anchor": "$35/hr or $350–700 trial",
            "next_step": "Find founder profile via YC link and DM on LinkedIn",
            "raw_source": f"mdFiles/{md_path.name}",
            "imported_at": now_iso,
        })
        if validated:
            docs.append(validated)
    return docs


class MdSyncService:
    """Syncs Markdown lead reports from mdFiles/ straight into MongoDB."""

    def __init__(self, md_dir: Path, lead_repo: LeadRepository) -> None:
        self._md_dir = md_dir
        self._repo = lead_repo

    def sync_all(self) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        specs = [
            ("leads-batch2-2026-12-28.md", lambda p: _parse_local_batch_md(p, "local_smb_batch2", now_iso)),
            ("leads-batch3-2026-12-28.md", lambda p: _parse_local_batch_md(p, "local_smb_batch3", now_iso)),
            ("leads-ai-startups-2026-12-28.md", lambda p: _parse_ai_startups_md(p, now_iso)),
        ]
        docs: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for fname, parser in specs:
            fpath = self._md_dir / fname
            if fpath.exists():
                parsed = parser(fpath)
                docs.extend(parsed)
                counts[fname] = len(parsed)
        affected = self._repo.upsert_many(docs)
        log_event(logger, "md_sync_complete", files_loaded=counts, total_upserted_or_matched=affected)
        return {"files_loaded": counts, "total_upserted_or_matched": affected}
