"""Presentation helpers converting raw repository documents into validated DTO dicts cleanly."""

from typing import Any

from app.models.dtos import (
    IdeaResponseDTO,
    JobProposalDTO,
    LeadResponseDTO,
    LocalLeadGenResponseDTO,
    PlaybookDTO,
    SentMailItemDTO,
    is_safe_http_url,
)


def _clean_str(doc: dict[str, Any], key: str, default: str = "") -> str:
    """Safely convert MongoDB fields (including explicit None) into strings without crashing Pydantic."""
    val = doc.get(key)
    return default if val is None else str(val)


def _clean_int(doc: dict[str, Any], key: str, default: int = 0) -> int:
    val = doc.get(key)
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _clean_float(doc: dict[str, Any], key: str, default: float = 0.0) -> float:
    val = doc.get(key)
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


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
    raw_link = _clean_str(doc, "website_or_link")
    safe_link = raw_link.strip() if is_safe_http_url(raw_link) else ""
    dto = LeadResponseDTO(
        lead_key=_clean_str(doc, "lead_key"),
        batch=_clean_str(doc, "batch"),
        segment=_clean_str(doc, "segment"),
        rank=_clean_int(doc, "rank", 0),
        name=_clean_str(doc, "name"),
        location=_clean_str(doc, "location"),
        category=_clean_str(doc, "category"),
        channel=_clean_str(doc, "channel"),
        email=_clean_str(doc, "email"),
        email_status=_clean_str(doc, "email_status"),
        phone_or_social=_clean_str(doc, "phone_or_social"),
        website_or_link=safe_link,
        problems=_coerce_str_list(doc.get("problems")),
        message_ready=_clean_str(doc, "message_ready", "N") or "N",
        email_subject=_clean_str(doc, "email_subject"),
        email_body=_clean_str(doc, "email_body"),
        offer_anchor=_clean_str(doc, "offer_anchor"),
        status=_clean_str(doc, "status", "Not Sent") or "Not Sent",
        send_date=_clean_str(doc, "send_date"),
        day3_followup=_clean_str(doc, "day3_followup"),
        day7_followup=_clean_str(doc, "day7_followup"),
        reply_notes=_clean_str(doc, "reply_notes"),
        next_step=_clean_str(doc, "next_step"),
    )
    return dto.model_dump()


def serialize_proposal(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a MongoDB freelance project proposal through JobProposalDTO."""
    raw_url = _clean_str(doc, "project_url")
    safe_url = raw_url.strip() if is_safe_http_url(raw_url) else ""
    dto = JobProposalDTO(
        source=_clean_str(doc, "source", "PeoplePerHour") or "PeoplePerHour",
        project_url=safe_url,
        title=_clean_str(doc, "title"),
        country=_clean_str(doc, "country"),
        city=_clean_str(doc, "city"),
        project_type=_clean_str(doc, "project_type"),
        budget=_clean_str(doc, "budget"),
        proposal_count=_clean_str(doc, "proposal_count"),
        posted_at=_clean_str(doc, "posted_at"),
        tier=_clean_str(doc, "tier", "skip") or "skip",
        score=_clean_int(doc, "score", 0),
        reason=_clean_str(doc, "reason"),
        proposal_body=_clean_str(doc, "proposal_body"),
        status=_clean_str(doc, "status", "draft") or "draft",
    )
    return dto.model_dump()


def serialize_sent_item(doc: dict[str, Any]) -> dict[str, Any]:
    """Safely serialize sent_mail records even when optional reply fields are null."""
    replied_raw = doc.get("replied_at")
    dto = SentMailItemDTO(
        message_id=_clean_str(doc, "message_id"),
        lead_key=_clean_str(doc, "lead_key"),
        batch=_clean_str(doc, "batch"),
        business=_clean_str(doc, "business"),
        recipient=_clean_str(doc, "recipient"),
        subject=_clean_str(doc, "subject"),
        sent_at=_clean_str(doc, "sent_at"),
        replied_at=None if replied_raw is None else str(replied_raw),
        reply_from=_clean_str(doc, "reply_from"),
        reply_subject=_clean_str(doc, "reply_subject"),
        source=_clean_str(doc, "source"),
    )
    return dto.model_dump()


def serialize_idea(doc: dict[str, Any]) -> dict[str, Any]:
    """Safely serialize MongoDB `ideas` documents through IdeaResponseDTO."""
    status_val = _clean_str(doc, "status", "exploring") or "exploring"
    if status_val not in {"exploring", "validating", "building", "dropped"}:
        status_val = "exploring"
    dto = IdeaResponseDTO(
        idea_key=_clean_str(doc, "idea_key"),
        problem=_clean_str(doc, "problem"),
        category=_clean_str(doc, "category", "SaaS") or "SaaS",
        target_audience=_clean_str(doc, "target_audience"),
        skills=_coerce_str_list(doc.get("skills")),
        budget_usd=_clean_int(doc, "budget_usd", 500),
        target_mrr_usd=_clean_int(doc, "target_mrr_usd", 2000),
        step_1_problem_brief=dict(doc.get("step_1_problem_brief") or {}),
        step_2_trustmrr=dict(doc.get("step_2_trustmrr") or {}),
        step_3_flippa=dict(doc.get("step_3_flippa") or {}),
        step_4_ideabrowser=dict(doc.get("step_4_ideabrowser") or {}),
        step_5_validation=dict(doc.get("step_5_validation") or {}),
        status=status_val,
        chosen_angle=_clean_str(doc, "chosen_angle"),
        validation_notes=_clean_str(doc, "validation_notes"),
        created_at=_clean_str(doc, "created_at"),
        updated_at=_clean_str(doc, "updated_at"),
    )
    return dto.model_dump()


def serialize_playbook(doc: dict[str, Any]) -> dict[str, Any]:
    """Normalize raw playbook records cleanly for template/JSON output."""
    dto = PlaybookDTO(
        playbook_key=_clean_str(doc, "playbook_key"),
        source=_clean_str(doc, "source"),
        sheet=_clean_str(doc, "sheet"),
        rows=list(doc.get("rows") or []),
        imported_at=_clean_str(doc, "imported_at"),
    )
    return dto.model_dump()


def serialize_local_leadgen(doc: dict[str, Any]) -> dict[str, Any]:
    """Safely serialize MongoDB `local_leadgen_sites` documents."""
    dto = LocalLeadGenResponseDTO(
        site_key=_clean_str(doc, "site_key"),
        service=_clean_str(doc, "service"),
        recommended_domain=_clean_str(doc, "recommended_domain"),
        estimated_domain_cost_yearly_usd=_clean_float(doc, "estimated_domain_cost_yearly_usd", 11.0),
        estimated_twilio_monthly_usd=_clean_float(doc, "estimated_twilio_monthly_usd", 1.0),
        top_5_markets=list(doc.get("top_5_markets") or []),
        qa_pages=list(doc.get("qa_pages") or []),
        twilio_phone_number=_clean_str(doc, "twilio_phone_number"),
        forward_to_phone=_clean_str(doc, "forward_to_phone"),
        connector_disclosure=_clean_str(doc, "connector_disclosure"),
        no_fake_gbp_listing=bool(doc.get("no_fake_gbp_listing", True)),
        google_search_console_checklist=_coerce_str_list(doc.get("google_search_console_checklist")),
        google_search_console_submitted=bool(doc.get("google_search_console_submitted", False)),
        domain_purchased=bool(doc.get("domain_purchased", False)),
        free_trial_calls_given=_clean_int(doc, "free_trial_calls_given", 0),
        flat_monthly_fee_usd=_clean_int(doc, "flat_monthly_fee_usd", 1000),
        months_to_10k_goal=_clean_int(doc, "months_to_10k_goal", 10),
        projected_10_month_revenue_usd=_clean_int(doc, "projected_10_month_revenue_usd", 10000),
        partner_pitch_template=_clean_str(doc, "partner_pitch_template"),
        partner_company_name=_clean_str(doc, "partner_company_name"),
        partner_company_email=_clean_str(doc, "partner_company_email"),
        status=_clean_str(doc, "status", "researching") or "researching",
        notes=_clean_str(doc, "notes"),
        created_at=_clean_str(doc, "created_at"),
        updated_at=_clean_str(doc, "updated_at"),
    )
    return dto.model_dump()


def serialize_playbook(doc: dict[str, Any]) -> dict[str, Any]:
    """Normalize raw playbook records cleanly for template/JSON output."""
    dto = PlaybookDTO(
        playbook_key=_clean_str(doc, "playbook_key"),
        source=_clean_str(doc, "source"),
        sheet=_clean_str(doc, "sheet"),
        rows=list(doc.get("rows") or []),
        imported_at=_clean_str(doc, "imported_at"),
    )
    return dto.model_dump()
