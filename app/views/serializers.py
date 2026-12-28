"""Presentation helpers converting raw repository documents into validated DTO dicts."""

from typing import Any

from app.models.dtos import JobProposalDTO, LeadResponseDTO


def serialize_lead(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a MongoDB lead document through LeadResponseDTO."""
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
        website_or_link=doc.get("website_or_link", ""),
        problems=list(doc.get("problems") or []),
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
    dto = JobProposalDTO(
        source=doc.get("source") or "PeoplePerHour",
        project_url=doc.get("project_url", ""),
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
