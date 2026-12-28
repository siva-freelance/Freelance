"""Presentation helpers converting raw repository documents into validated DTO dicts."""

from typing import Any

from app.models.dtos import JobProposalDTO, LeadResponseDTO, is_safe_http_url


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if v is not None]
    return [str(value)]


def serialize_lead(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a MongoDB lead document through LeadResponseDTO."""
    raw_link = doc.get("website_or_link", "")
    safe_link = raw_link if is_safe_http_url(raw_link) else ""
    dto = LeadResponseDTO(
        lead_key=doc.get("lead_key", ""),
        batch=doc.get("batch", ""),
        segment=doc.get("segment", ""),
        rank=int(doc.get("rank") or 0),
        name=doc.get("name", ""),
        location=doc.get("location", ""),
        category=doc.get("category", ""),
        channel=doc.get("channel", ""),
        email=doc.get("email", ""),
        email_status=doc.get("email_status", ""),
        website_or_link=safe_link,
        problems=_coerce_str_list(doc.get("problems")),
        message_ready=doc.get("message_ready", "N"),
        email_subject=doc.get("email_subject", ""),
        email_body=doc.get("email_body", ""),
        offer_anchor=doc.get("offer_anchor", ""),
        status=doc.get("status", "Not Sent"),
        send_date=str(doc.get("send_date") or ""),
        day3_followup=str(doc.get("day3_followup") or ""),
        day7_followup=str(doc.get("day7_followup") or ""),
        reply_notes=doc.get("reply_notes", ""),
        next_step=doc.get("next_step", ""),
    )
    return dto.model_dump()


def serialize_proposal(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a MongoDB freelance project proposal through JobProposalDTO."""
    raw_url = doc.get("project_url", "")
    safe_url = raw_url if is_safe_http_url(raw_url) else "https://invalid.local/"
    dto = JobProposalDTO(
        source=doc.get("source") or "PeoplePerHour",
        project_url=safe_url,
        title=doc.get("title", ""),
        country=doc.get("country", ""),
        city=doc.get("city", ""),
        project_type=doc.get("project_type", ""),
        budget=doc.get("budget", ""),
        proposal_count=str(doc.get("proposal_count") or ""),
        posted_at=doc.get("posted_at", ""),
        tier=doc.get("tier", "skip"),
        score=int(doc.get("score") or 0),
        reason=doc.get("reason", ""),
        proposal_body=doc.get("proposal_body", ""),
        status=doc.get("status", "draft"),
    )
    return dto.model_dump()
