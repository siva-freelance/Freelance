"""Strict Data Transfer Objects (DTOs) with normalization, URL safety, and domain validation."""

from typing import Any, Literal, Optional
from urllib.parse import urlparse
from pydantic import BaseModel, ConfigDict, Field, field_validator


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


def is_safe_http_url(url: str | None) -> bool:
    """Return True only for absolute http:// or https:// URLs with a valid host."""
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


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
            raise ValueError("website_or_link must be an http:// or https:// URL")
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


class ProjectListingDTO(StrictDTO):
    """Canonical normalized freelance listing DTO used across PeoplePerHour, Twine, and manual intake."""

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
            raise ValueError("project_url must be a valid http:// or https:// URL")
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

    @field_validator("project_url")
    @classmethod
    def _require_http_url(cls, value: str) -> str:
        if not is_safe_http_url(value):
            raise ValueError("project_url must be a valid http:// or https:// URL")
        return value

    def to_listing_dto(self, default_source: str) -> ProjectListingDTO:
        return ProjectListingDTO(
            source=self.source or default_source,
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


class JobScanRequestDTO(StrictDTO):
    """Request parameters for scanning public freelance boards into MongoDB."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    source: Literal["all", "peopleperhour", "twine"] = "all"
    country: Literal["uk", "us", "both"] = "both"
    days: int = Field(default=30, ge=1, le=365)
    signature: Optional[str] = None


class SourceStatusDTO(StrictDTO):
    """Per-source outcome within a multi-source job scan."""

    source: str
    status: Literal["ok", "error"]
    eligible_count: int = 0
    error: str = ""


class JobScanResponseDTO(StrictDTO):
    """Result summary after scanning sources and drafting proposals in MongoDB."""

    scanned_eligible: int
    uk_count: int
    us_count: int
    proposals_high: int
    proposals_medium: int
    proposals_skipped: int
    sources: list[SourceStatusDTO] = Field(default_factory=list)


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


class SourceCatalogItemDTO(StrictDTO):
    """Platform catalog entry describing automatic vs manual discovery sources."""

    name: str
    url: str
    mode: str
    note: str = ""


class SendBatchRequestDTO(StrictDTO):
    """Request to preview or send outreach emails for a MongoDB lead batch."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    batch: str = Field(..., min_length=1)
    limit: int = Field(default=10, ge=1, le=50)
    signature: Optional[str] = None
    dry_run: bool = Field(default=True, description="Defaults to true so emails are previewed safely before sending.")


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


class MdSyncResponseDTO(StrictDTO):
    """Result of syncing Markdown lead files directly into MongoDB (without CSV)."""

    files_loaded: dict[str, int]
    total_upserted_or_matched: int


class HealthResponseDTO(StrictDTO):
    """Service and database readiness summary."""

    status: Literal["ok", "degraded"]
    app_name: str
    version: str
    environment: str
    mongo_connected: bool
    counts: dict[str, int] = Field(default_factory=dict)
    error: str = ""
