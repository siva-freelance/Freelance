"""Strict Data Transfer Objects (DTOs) with normalization, URL safety, and domain validation."""

import ipaddress
import re
from typing import Any, Literal, Optional
from urllib.parse import urlparse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def normalize_country_value(value: str | None) -> str:
    """Normalize UK/US country aliases into canonical display names."""
    text = (value or "").strip().lower()
    if text in {
        "uk",
        "u.k.",
        "united kingdom",
        "great britain",
        "england",
        "scotland",
        "wales",
        "northern ireland",
    }:
        return "United Kingdom"
    if text in {
        "us",
        "u.s.",
        "usa",
        "u.s.a.",
        "united states",
        "united states of america",
    }:
        return "United States"
    return value.strip() if isinstance(value, str) else ""


def normalize_project_type_value(value: str | None) -> str:
    """Normalize project type strings (e.g., 'fixed price' -> 'fixed_price')."""
    return (value or "").strip().lower().replace("-", "_").replace(" ", "_")


def normalize_template_placeholders(body: str | None, signature: str = "Siva") -> str:
    """Replace legacy '[Your Name]' closings with 'Regards,\\n<signature>' without altering blank/custom bodies."""
    if not isinstance(body, str) or not body.strip():
        return ""
    sig = (signature or "Siva").strip() or "Siva"
    updated = re.sub(
        r"(?:\r?\n)*[ \t]*(?:(?:Best|Regards),?[ \t]*\r?\n[ \t]*\[Your Name\]|(?:Best|Regards),[ \t]*\[Your Name\]|[—–-][ \t]*\[Your Name\])\s*$",
        f"\n\nRegards,\n{sig}",
        body,
        flags=re.IGNORECASE,
    )
    if "[your name]" in updated.lower():
        updated = re.sub(r"\[Your Name\]", sig, updated, flags=re.IGNORECASE)
    return updated


def is_safe_http_url(url: str | None) -> bool:
    """Return True only for external http:// or https:// URLs without loopback/private IP literals or CRLF."""
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or "\r" in cleaned or "\n" in cleaned:
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return bool(ip.is_global) and not ip.is_multicast


def _reject_crlf(value: str, field_name: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError(f"{field_name} cannot contain CR or LF characters.")
    return value


class StrictDTO(BaseModel):
    """Base DTO stripping stray string whitespace."""

    model_config = ConfigDict(str_strip_whitespace=True)


class LeadCreateDTO(StrictDTO):
    """DTO to create or upsert a lead record in MongoDB."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    lead_key: Optional[str] = Field(default=None, description="Optional unique key; auto-derived when omitted.")
    batch: str = Field(..., min_length=1, max_length=64)
    segment: str = Field(default="Custom")
    rank: int = Field(default=0, ge=0)
    name: str = Field(..., min_length=1, max_length=200)
    location: str = Field(default="")
    category: str = Field(default="")
    channel: str = Field(default="Email")
    email: str = Field(default="")
    email_status: str = Field(default="")
    phone_or_social: str = Field(default="")
    website_or_link: str = Field(default="")
    problems: list[str] = Field(default_factory=list)
    email_subject: str = Field(default="")
    email_body: str = Field(default="")
    offer_anchor: str = Field(default="")
    next_step: str = Field(default="")

    @field_validator("website_or_link")
    @classmethod
    def _validate_website_url(cls, value: str) -> str:
        if value and not is_safe_http_url(value):
            raise ValueError("website_or_link must be a public http:// or https:// URL")
        return value

    @field_validator("email")
    @classmethod
    def _validate_email_no_crlf(cls, value: str) -> str:
        return _reject_crlf(value, "email")

    @field_validator("email_subject")
    @classmethod
    def _validate_subject_no_crlf(cls, value: str) -> str:
        return _reject_crlf(value, "email_subject")


class LeadStatusUpdateDTO(StrictDTO):
    """DTO to update a lead's pipeline status and notes."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    status: Literal["Not Sent", "Sending", "Sent", "Replied", "Call Booked", "Won", "Skipped"]
    reply_notes: Optional[str] = None
    next_step: Optional[str] = None


class LeadTemplateUpdateDTO(StrictDTO):
    """DTO to edit a lead's outreach email template and optional contact email in MongoDB."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    email_subject: str = Field(..., min_length=1, max_length=200)
    email_body: str = Field(..., min_length=1, max_length=4000)
    email: Optional[str] = Field(default=None, max_length=200)

    @field_validator("email_subject")
    @classmethod
    def _validate_subject_no_crlf(cls, value: str) -> str:
        return _reject_crlf(value, "email_subject")

    @field_validator("email")
    @classmethod
    def _validate_email_no_crlf(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            return _reject_crlf(value, "email")
        return value


class LeadResponseDTO(StrictDTO):
    """Serialized lead DTO returned by API and view serializers."""

    lead_key: str
    batch: str
    segment: str = ""
    rank: int = 0
    name: str
    location: str = ""
    category: str = ""
    channel: str = ""
    email: str = ""
    email_status: str = ""
    phone_or_social: str = ""
    website_or_link: str = ""
    problems: list[str] = Field(default_factory=list)
    message_ready: str = "N"
    email_subject: str = ""
    email_body: str = ""
    offer_anchor: str = ""
    status: str = "Not Sent"
    send_date: str = ""
    day3_followup: str = ""
    day7_followup: str = ""
    reply_notes: str = ""
    next_step: str = ""
    phone_outreach_status: str = ""


class ProjectListingDTO(StrictDTO):
    """Canonical normalized freelance listing DTO used across PeoplePerHour, Twine, WWR, and manual intake."""

    source: str = Field(default="PeoplePerHour", min_length=1)
    country: str = Field(default="")
    city: str = Field(default="")
    title: str = Field(..., min_length=1)
    project_type: str = Field(default="")
    budget: str = Field(default="")
    posted_at: str = Field(default="")
    proposal_count: str = Field(default="")
    project_url: str = Field(..., min_length=1)
    description: str = Field(default="")
    status: str = Field(default="open")

    @field_validator("country", mode="before")
    @classmethod
    def _clean_country(cls, v: object) -> str:
        return normalize_country_value(str(v) if v is not None else "")

    @field_validator("project_type", mode="before")
    @classmethod
    def _clean_project_type(cls, v: object) -> str:
        return normalize_project_type_value(str(v) if v is not None else "")

    @field_validator("proposal_count", mode="before")
    @classmethod
    def _clean_proposal_count(cls, v: object) -> str:
        return "" if v is None else str(v).strip()

    @field_validator("status", mode="before")
    @classmethod
    def _clean_status(cls, v: object) -> str:
        return (str(v) if v is not None else "open").strip().lower() or "open"

    @field_validator("project_url")
    @classmethod
    def _validate_http_url(cls, value: str) -> str:
        if not is_safe_http_url(value):
            raise ValueError("project_url must be a valid public http:// or https:// URL")
        return value


class ManualProjectItemDTO(StrictDTO):
    """Single manually discovered project submitted to the API (replaces manual CSV import)."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    source: Optional[str] = None
    country: str = Field(..., min_length=1)
    city: str = Field(default="")
    title: str = Field(..., min_length=1)
    project_type: str = Field(..., min_length=1)
    budget: str = Field(default="")
    posted_at: str = Field(..., min_length=1)
    proposal_count: str = Field(default="")
    project_url: str = Field(..., min_length=1)
    description: str = Field(default="")
    status: str = Field(default="open")

    @field_validator("country", mode="before")
    @classmethod
    def _clean_country(cls, v: object) -> str:
        return normalize_country_value(str(v) if v is not None else "")

    @field_validator("project_type", mode="before")
    @classmethod
    def _clean_project_type(cls, v: object) -> str:
        return normalize_project_type_value(str(v) if v is not None else "")

    @field_validator("project_url")
    @classmethod
    def _validate_http_url(cls, value: str) -> str:
        if not is_safe_http_url(value):
            raise ValueError("project_url must be a valid public http:// or https:// URL")
        return value

    def to_listing_dto(self, default_source: str) -> ProjectListingDTO:
        return ProjectListingDTO(
            source=(self.source or default_source).strip(),
            country=self.country,
            city=self.city,
            title=self.title,
            project_type=self.project_type,
            budget=self.budget,
            posted_at=self.posted_at,
            proposal_count=self.proposal_count,
            project_url=self.project_url,
            description=self.description,
            status=self.status,
        )


class ManualProjectsImportRequestDTO(StrictDTO):
    """Batch request to import manually collected freelance jobs directly into MongoDB."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    default_source: str = Field(default="Upwork", min_length=1, max_length=64)
    country: Literal["uk", "us", "both"] = "both"
    days: int = Field(default=30, ge=1, le=365)
    signature: Optional[str] = None
    items: list[ManualProjectItemDTO] = Field(..., min_length=1, max_length=200)


class ManualProjectsImportResponseDTO(StrictDTO):
    """Summary of a manual JSON project import run."""

    submitted: int
    eligible_saved: int
    rejected_count: int
    proposals_high: int
    proposals_medium: int
    proposals_skipped: int
    rejected_reasons: list[dict[str, str]] = Field(default_factory=list)


class JobProposalDTO(StrictDTO):
    """Serialized freelance project and drafted proposal DTO."""

    source: str = "PeoplePerHour"
    project_url: str
    title: str
    country: str
    city: str = ""
    project_type: str = ""
    budget: str = ""
    proposal_count: str = ""
    posted_at: str = ""
    tier: str
    score: int
    reason: str
    proposal_body: str
    status: str


class JobProposalUpdateDTO(StrictDTO):
    """Update the application workflow or editable proposal code."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    status: Literal["draft", "ready", "applied", "rejected", "skipped"] = "draft"
    proposal_body: Optional[str] = Field(default=None, max_length=10000)


class SourceCatalogItemDTO(StrictDTO):
    """Platform catalog entry describing discovery mode and URL across SOURCE_CATALOG."""

    name: str
    url: str
    mode: str
    note: str = ""


class SourceCatalogStatusDTO(StrictDTO):
    """Per-source outcome across all 16 SOURCE_CATALOG discovery websites."""

    source: str
    url: str
    mode: str
    status: Literal["ok", "auth_required", "blocked", "manual_only", "error"]
    eligible_count: int = 0
    note: str = ""
    error: str = ""


class UnifiedSearchResponseDTO(StrictDTO):
    """Parameter-free GET /api/search response: discovers leads, saves to DB, and drafts template emails."""

    catalog_total: int = 16
    proposals_saved: int = 0
    proposals_high: int = 0
    proposals_medium: int = 0
    proposals_skipped: int = 0
    manual_files_loaded: dict[str, int] = Field(default_factory=dict)
    local_leads_discovered: int = 0
    total_leads_saved: int = 0
    templates_generated: int = 0
    emailable_ready_count: int = 0
    sources: list[SourceCatalogStatusDTO] = Field(default_factory=list)
    agent_summary: dict[str, Any] = Field(default_factory=dict)
    leads: list[LeadResponseDTO] = Field(default_factory=list)
    proposals: list[JobProposalDTO] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class SearchSendRequestDTO(StrictDTO):
    """Request DTO for POST /api/search/send to email respective DB clients safely."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    lead_key: Optional[str] = None
    batch: Optional[str] = None
    limit: int = Field(default=10, ge=1, le=50)
    signature: Optional[str] = None
    approved: bool = Field(
        default=False,
        description="Defaults to false (safe dry-run preview). Set true to actually dispatch Gmail emails.",
    )


class IdeaCreateDTO(StrictDTO):
    """Request DTO for POST /api/getIdea following the 5-step problem-first flow."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    problem: str = Field(default="", max_length=500, description="Optional problem; getIdea generates an idea when blank.")
    category: str = Field(default="SaaS", max_length=80)
    target_audience: str = Field(default="", max_length=200)
    skills: list[str] = Field(default_factory=list, max_length=20)
    budget_usd: int = Field(default=500, ge=0, le=500000)
    target_mrr_usd: int = Field(default=2000, ge=100, le=1000000)
    fetch_live_trustmrr: bool = True
    notes: str = Field(default="", max_length=1000)


class IdeaStatusUpdateDTO(StrictDTO):
    """Request DTO to pick/validate/advance an idea in MongoDB."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    status: Literal["exploring", "validating", "building", "dropped"]
    chosen_angle: Optional[str] = Field(default=None, max_length=300)
    validation_notes: Optional[str] = Field(default=None, max_length=1000)


class IdeaResponseDTO(StrictDTO):
    """5-step startup idea research & validation dossier stored in MongoDB."""

    idea_key: str
    problem: str
    category: str = "SaaS"
    target_audience: str = ""
    skills: list[str] = Field(default_factory=list)
    budget_usd: int = 500
    target_mrr_usd: int = 2000
    step_1_problem_brief: dict[str, Any] = Field(default_factory=dict)
    step_2_trustmrr: dict[str, Any] = Field(default_factory=dict)
    step_3_flippa: dict[str, Any] = Field(default_factory=dict)
    step_4_ideabrowser: dict[str, Any] = Field(default_factory=dict)
    step_5_validation: dict[str, Any] = Field(default_factory=dict)
    status: Literal["exploring", "validating", "building", "dropped"] = "exploring"
    chosen_angle: str = ""
    validation_notes: str = ""
    created_at: str = ""
    updated_at: str = ""


class LocalLeadGenCandidateInputDTO(StrictDTO):
    """Single US town + service niche candidate evaluated in Step 1 of localLeadGen."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    city: str = Field(..., min_length=2, max_length=80)
    state: str = Field(..., min_length=2, max_length=40)
    service: str = Field(..., min_length=2, max_length=80)
    monthly_searches_estimate: int = Field(default=0, ge=0, le=500000)
    competitor_companies_override: Optional[int] = Field(default=None, ge=0, le=10000)


class LocalLeadGenCreateDTO(StrictDTO):
    """Request DTO for POST /api/localLeadGen covering all 6 rank-and-rent steps."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    service: str = Field(..., min_length=2, max_length=80)
    candidates: list[LocalLeadGenCandidateInputDTO] = Field(..., min_length=1, max_length=20)
    questions: list[str] = Field(default_factory=list, max_length=20)
    twilio_phone_number: str = Field(default="", max_length=40)
    forward_to_phone: str = Field(default="", max_length=40)
    flat_monthly_fee_usd: int = Field(default=1000, ge=100, le=50000)
    connector_disclosure: str = Field(
        default="Disclosure: This independent site connects homeowners and local customers with licensed local service companies.",
        min_length=15,
        max_length=400,
    )
    no_fake_gbp_listing: Literal[True] = True
    lookup_live_competitors: bool = True

    @field_validator("connector_disclosure")
    @classmethod
    def _validate_disclosure_language(cls, value: str) -> str:
        lower = value.lower()
        if not any(word in lower for word in ("connect", "match", "referral", "independent", "network")):
            raise ValueError("connector_disclosure must explicitly state that you connect customers with local companies.")
        return value

    @field_validator("twilio_phone_number", "forward_to_phone")
    @classmethod
    def _validate_phone_no_crlf(cls, value: str) -> str:
        cleaned = _reject_crlf(value, "phone")
        if cleaned and not re.fullmatch(r"[+0-9()\-\s]{6,25}", cleaned):
            raise ValueError("Phone number must contain valid phone digits and punctuation.")
        return cleaned


class LocalLeadGenUpdateDTO(StrictDTO):
    """Request DTO for PATCH /api/localLeadGen/{site_key} workflow progress."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    status: Optional[
        Literal["researching", "domain_bought", "site_live", "gsc_submitted", "first_calls_free", "rented_monthly"]
    ] = None
    domain_purchased: Optional[bool] = None
    google_search_console_submitted: Optional[bool] = None
    free_trial_calls_given: Optional[int] = Field(default=None, ge=0, le=1000)
    partner_company_name: Optional[str] = Field(default=None, max_length=150)
    partner_company_email: Optional[str] = Field(default=None, max_length=150)
    notes: Optional[str] = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _check_email(self) -> "LocalLeadGenUpdateDTO":
        if self.partner_company_email:
            _reject_crlf(self.partner_company_email, "partner_company_email")
        return self


class LocalLeadGenResponseDTO(StrictDTO):
    """6-step local lead-gen rank-and-rent site plan & revenue tracker persisted in MongoDB."""

    site_key: str
    service: str
    recommended_domain: str
    estimated_domain_cost_yearly_usd: float = 11.0
    estimated_twilio_monthly_usd: float = 1.0
    top_5_markets: list[dict[str, Any]] = Field(default_factory=list)
    qa_pages: list[dict[str, Any]] = Field(default_factory=list)
    twilio_phone_number: str = ""
    forward_to_phone: str = ""
    connector_disclosure: str
    no_fake_gbp_listing: bool = True
    google_search_console_checklist: list[str] = Field(default_factory=list)
    google_search_console_submitted: bool = False
    domain_purchased: bool = False
    free_trial_calls_given: int = 0
    flat_monthly_fee_usd: int = 1000
    months_to_10k_goal: int = 10
    projected_10_month_revenue_usd: int = 10000
    partner_pitch_template: str = ""
    partner_company_name: str = ""
    partner_company_email: str = ""
    status: str = "researching"
    notes: str = ""
    created_at: str = ""
    updated_at: str = ""


class SendBatchRequestDTO(StrictDTO):
    """Request to preview or send outreach emails for a MongoDB lead batch."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    batch: str = Field(..., min_length=1)
    limit: int = Field(default=10, ge=1, le=50)
    signature: Optional[str] = None
    dry_run: bool = Field(default=True, description="Defaults to true so emails are previewed safely before sending.")
    approved: bool = Field(default=False, description="Must be true to dispatch email after reviewing the dry run.")


class SendApprovedRequestDTO(StrictDTO):
    """Explicit approval to send one previously reviewed lead email."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    lead_key: str = Field(..., min_length=1)
    approved: Literal[True]
    signature: Optional[str] = None


class PhoneOutreachRequestDTO(StrictDTO):
    """Explicit approval and consent confirmation for one SMS + WhatsApp lead message."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    lead_key: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=1600)
    approved: Literal[True]
    recipient_opted_in: Literal[True]


class PhoneOutreachResponseDTO(StrictDTO):
    """Result of one approved phone outreach attempt."""

    lead_key: str
    business: str
    phone_number: str
    status: Literal["sent"]
    channels_sent: list[Literal["sms", "whatsapp"]]
    provider_message_ids: dict[str, str]


class SendBatchItemDTO(StrictDTO):
    """Per-recipient outcome of an outreach batch run."""

    lead_key: str
    business: str
    email: str
    subject: str
    word_count: int
    action: Literal["dry_run", "sent", "skipped"]
    reason: str = ""
    message_id: str = ""


class SendBatchResponseDTO(StrictDTO):
    """Batch send summary."""

    batch: str
    dry_run: bool
    sent_count: int
    skipped_count: int
    items: list[SendBatchItemDTO]


class ReplyCheckResponseDTO(StrictDTO):
    """Summary of an IMAP inbox check against pending MongoDB sent_mail records."""

    checked_inbox_messages: int
    pending_sent_count: int
    new_replies_found: int
    bounces_seen: int
    replies: list[dict] = Field(default_factory=list)
    bounces: list[dict] = Field(default_factory=list)


class SentMailItemDTO(StrictDTO):
    """Serialized sent email record."""

    message_id: str
    lead_key: str = ""
    batch: str = ""
    business: str = ""
    recipient: str
    subject: str
    sent_at: str
    replied_at: Optional[str] = None
    reply_from: str = ""
    reply_subject: str = ""
    source: str = ""


class SentMailSummaryDTO(StrictDTO):
    total: int
    replied: int
    awaiting: int


class SentMailListResponseDTO(StrictDTO):
    summary: SentMailSummaryDTO
    items: list[SentMailItemDTO]


class FollowupDueDTO(StrictDTO):
    """Unreplied sent email eligible for manual follow-up."""

    message_id: str
    lead_key: str = ""
    business: str = ""
    recipient: str
    subject: str
    sent_at: str
    age_days: int


class FollowupsResponseDTO(StrictDTO):
    after_days: int
    due_count: int
    items: list[FollowupDueDTO]


class PlaybookDTO(StrictDTO):
    playbook_key: str
    source: str = ""
    sheet: str = ""
    rows: list[list[Any]] = Field(default_factory=list)
    imported_at: str = ""


class HealthResponseDTO(StrictDTO):
    """Service and database readiness summary."""

    status: Literal["ok", "degraded"]
    app_name: str
    version: str
    environment: str
    mongo_connected: bool
    counts: dict[str, int] = Field(default_factory=dict)
    error: str = ""
    scheduler: dict[str, Any] | None = None
