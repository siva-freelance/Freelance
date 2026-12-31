"""REST API controller exposing streamlined search, outreach, idea, and local lead-gen endpoints."""

from contextlib import nullcontext
import hmac
import http.client
import imaplib
import smtplib
from urllib.error import HTTPError, URLError

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request

from app.config.settings import Settings
from app.controllers.deps import (
    collect_health_counts,
    get_business_search_service,
    get_idea_service,
    get_lead_repo,
    get_leadgen_service,
    get_md_sync_service,
    get_mongo_dep,
    get_outreach_service,
    get_playbook_repo,
    get_pph_service,
    get_sent_repo,
    get_settings_dep,
)
from app.models.database import MongoManager
from app.models.dtos import (
    FollowupsResponseDTO,
    HealthResponseDTO,
    IdeaCreateDTO,
    IdeaResponseDTO,
    IdeaStatusUpdateDTO,
    JobProposalDTO,
    JobProposalUpdateDTO,
    LeadCreateDTO,
    LeadResponseDTO,
    LeadStatusUpdateDTO,
    LeadTemplateUpdateDTO,
    LocalLeadGenCreateDTO,
    LocalLeadGenResponseDTO,
    LocalLeadGenUpdateDTO,
    ManualProjectsImportRequestDTO,
    ManualProjectsImportResponseDTO,
    PhoneOutreachRequestDTO,
    PhoneOutreachResponseDTO,
    PlaybookDTO,
    ReplyCheckResponseDTO,
    SearchSendRequestDTO,
    SendApprovedRequestDTO,
    SendBatchRequestDTO,
    SendBatchResponseDTO,
    SentMailListResponseDTO,
    UnifiedSearchResponseDTO,
)
from app.models.repositories import LeadRepository, PlaybookRepository, SentMailRepository
from app.services.business_search_service import BusinessSearchService
from app.services.idea_service import IdeaService
from app.services.local_leadgen_service import LocalLeadGenService
from app.services.md_sync_service import MdSyncService
from app.services.outreach_service import OutreachService, PhoneOutreachSendError
from app.services.pph_service import PphService
from app.views.serializers import (
    serialize_idea,
    serialize_lead,
    serialize_local_leadgen,
    serialize_proposal,
    serialize_sent_item,
)

from pymongo.errors import PyMongoError

router = APIRouter()


@router.get("/health", response_model=HealthResponseDTO, tags=["System"])
def health(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    mongo: MongoManager = Depends(get_mongo_dep),
) -> HealthResponseDTO:
    """Readiness probe checking MongoDB connectivity and scheduler telemetry."""
    sched = getattr(request.app.state, "scheduler", None)
    sched_snap = sched.snapshot() if sched is not None else None
    try:
        counts = collect_health_counts(mongo)
        return HealthResponseDTO(
            status="ok",
            app_name=settings.app_name,
            version=settings.app_version,
            environment=settings.app_env,
            mongo_connected=True,
            counts=counts,
            scheduler=sched_snap,
        )
    except (PyMongoError, ValueError) as exc:
        return HealthResponseDTO(
            status="degraded",
            app_name=settings.app_name,
            version=settings.app_version,
            environment=settings.app_env,
            mongo_connected=False,
            error=type(exc).__name__,
            scheduler=sched_snap,
        )


@router.get("/api/leads", response_model=list[LeadResponseDTO], tags=["Leads"])
def list_leads(
    batch: str | None = Query(default=None),
    status: str | None = Query(default=None),
    has_email: bool | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    repo: LeadRepository = Depends(get_lead_repo),
) -> list[dict]:
    """List leads directly from MongoDB with optional filters."""
    return [serialize_lead(d) for d in repo.list_leads(batch=batch, status=status, has_email=has_email, limit=limit)]


@router.post("/api/leads", response_model=LeadResponseDTO, status_code=201, tags=["Leads"])
def upsert_lead(
    payload: LeadCreateDTO,
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """Create or idempotently update a lead directly in MongoDB without resetting status."""
    saved = service.upsert_lead(payload)
    return serialize_lead(saved)


@router.patch("/api/leads/{lead_key:path}/status", response_model=LeadResponseDTO, tags=["Leads"])
def update_lead_status(
    lead_key: str,
    payload: LeadStatusUpdateDTO,
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """Update a lead's pipeline status and notes."""
    try:
        updated = service.update_lead_status(lead_key, payload)
        return serialize_lead(updated)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/api/leads/{lead_key:path}/template", response_model=LeadResponseDTO, tags=["Leads"])
def update_lead_template(
    lead_key: str,
    payload: LeadTemplateUpdateDTO,
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """Save edited outreach subject/body template (and optional recipient email) for a lead in MongoDB."""
    try:
        updated = service.update_lead_template(lead_key, payload)
        return serialize_lead(updated)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/search", response_model=UnifiedSearchResponseDTO, tags=["Unified Search"])
def unified_search(
    request: Request,
    pph_service: PphService = Depends(get_pph_service),
    md_service: MdSyncService = Depends(get_md_sync_service),
    agent_service: BusinessSearchService = Depends(get_business_search_service),
) -> dict:
    """Parameter-free search: discovers leads across SOURCE_CATALOG + mdFiles + OSM, saves to MongoDB, and drafts email templates."""
    scheduler = getattr(request.app.state, "scheduler", None)
    lock_cm = scheduler.hold_lock(blocking=True) if scheduler is not None else nullcontext(True)
    try:
        with lock_cm:
            res = agent_service.run_unified_search(pph_service=pph_service, md_sync_service=md_service)
    except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    res["leads"] = [serialize_lead(d) for d in res.get("leads", [])]
    res["proposals"] = [serialize_proposal(p) for p in res.get("proposals", [])]
    return res


@router.post("/api/search/send", response_model=SendBatchResponseDTO, tags=["Unified Search"])
def send_discovered_leads(
    payload: SearchSendRequestDTO = Body(default_factory=SearchSendRequestDTO),
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """Preview (approved=false default) or send stored email templates to respective DB client(s) when approved=true."""
    try:
        return service.send_search_leads(
            lead_key=payload.lead_key,
            batch=payload.batch,
            limit=payload.limit,
            signature=payload.signature,
            approved=payload.approved,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/getIdea", response_model=IdeaResponseDTO, status_code=201, tags=["Idea Discovery"])
def create_or_evaluate_idea(
    payload: IdeaCreateDTO,
    service: IdeaService = Depends(get_idea_service),
) -> dict:
    """Evaluate a problem through TrustMRR, Flippa multiples, and IdeaBrowser validation steps in MongoDB."""
    return serialize_idea(service.create_or_evaluate(payload))


@router.get("/api/getIdea", response_model=list[IdeaResponseDTO], tags=["Idea Discovery"])
def list_ideas(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    service: IdeaService = Depends(get_idea_service),
) -> list[dict]:
    """List saved problem-first venture evaluations from MongoDB."""
    return [serialize_idea(doc) for doc in service.list_ideas(status=status, limit=limit)]


@router.patch("/api/getIdea/{idea_key:path}", response_model=IdeaResponseDTO, tags=["Idea Discovery"])
def update_idea_status(
    idea_key: str,
    payload: IdeaStatusUpdateDTO,
    service: IdeaService = Depends(get_idea_service),
) -> dict:
    """Update validation status, chosen angle, or notes for a saved idea."""
    try:
        return serialize_idea(service.update_idea(idea_key, payload))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/localLeadGen", response_model=LocalLeadGenResponseDTO, status_code=201, tags=["Local LeadGen"])
def create_local_leadgen_plan(
    payload: LocalLeadGenCreateDTO,
    service: LocalLeadGenService = Depends(get_leadgen_service),
) -> dict:
    """Run the 6-step US town service lead-gen site builder & $1,000/mo revenue tracker into MongoDB."""
    return serialize_local_leadgen(service.create_plan(payload))


@router.get("/api/localLeadGen", response_model=list[LocalLeadGenResponseDTO], tags=["Local LeadGen"])
def list_local_leadgen_plans(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    service: LocalLeadGenService = Depends(get_leadgen_service),
) -> list[dict]:
    """List local rank-and-rent site plans and partner call deals stored in MongoDB."""
    return [serialize_local_leadgen(doc) for doc in service.list_plans(status=status, limit=limit)]


@router.patch("/api/localLeadGen/{site_key:path}", response_model=LocalLeadGenResponseDTO, tags=["Local LeadGen"])
def update_local_leadgen_plan(
    site_key: str,
    payload: LocalLeadGenUpdateDTO,
    service: LocalLeadGenService = Depends(get_leadgen_service),
) -> dict:
    """Update domain purchase, GSC indexing, free trial calls, or flat-fee monthly rental status."""
    try:
        return serialize_local_leadgen(service.update_plan(site_key, payload))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/jobs/import", response_model=ManualProjectsImportResponseDTO, tags=["Job Discovery"])
def import_manual_jobs(
    payload: ManualProjectsImportRequestDTO,
    service: PphService = Depends(get_pph_service),
) -> ManualProjectsImportResponseDTO:
    """Validate and import manually collected projects from gated boards directly to MongoDB."""
    return service.import_manual_projects(payload)


@router.get("/api/jobs/proposals", response_model=list[JobProposalDTO], tags=["Job Discovery"])
def list_job_proposals(
    tier: str | None = Query(default=None),
    source: str | None = Query(default=None),
    country: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    service: PphService = Depends(get_pph_service),
) -> list[dict]:
    """Fetch scored freelance proposals directly from MongoDB with optional filters."""
    return [serialize_proposal(p) for p in service.list_proposals(tier=tier, source=source, country=country, limit=limit)]


@router.patch("/api/jobs/proposals/{project_url:path}", response_model=JobProposalDTO, tags=["Job Discovery"])
def update_job_proposal(
    project_url: str,
    payload: JobProposalUpdateDTO,
    service: PphService = Depends(get_pph_service),
) -> dict:
    """Save application code edits and update a freelance job proposal workflow status."""
    try:
        updated = service.update_proposal(project_url, payload)
        return serialize_proposal(updated)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/outreach/send", response_model=SendBatchResponseDTO, tags=["Outreach"])
def send_outreach_batch(
    payload: SendBatchRequestDTO,
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """Preview (dry_run=true) or dispatch outreach emails for a MongoDB batch via Gmail SMTP."""
    try:
        return service.send_batch(
            batch=payload.batch,
            limit=payload.limit,
            signature=payload.signature,
            dry_run=payload.dry_run,
            approved=payload.approved,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/outreach/send-approved", response_model=SendBatchResponseDTO, tags=["Outreach"])
def send_approved_outreach(
    payload: SendApprovedRequestDTO,
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """Send exactly one previously reviewed lead email after explicit approval."""
    try:
        return service.send_approved_lead(
            lead_key=payload.lead_key,
            signature=payload.signature,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def require_phone_outreach_key(
    x_outreach_key: str = Header(default="", alias="X-Outreach-Key"),
    settings: Settings = Depends(get_settings_dep),
) -> None:
    """Keep the billable phone-send route inaccessible without its configured secret."""
    expected_key = settings.outreach_send_api_key
    if not expected_key:
        raise HTTPException(status_code=503, detail="Phone outreach is unavailable until OUTREACH_SEND_API_KEY is configured.")
    if not hmac.compare_digest(x_outreach_key, expected_key):
        raise HTTPException(status_code=401, detail="Invalid outreach approval key.")


@router.post(
    "/api/outreach/send-phone-approved",
    response_model=PhoneOutreachResponseDTO,
    tags=["Outreach"],
    dependencies=[Depends(require_phone_outreach_key)],
)
def send_approved_phone_outreach(
    payload: PhoneOutreachRequestDTO,
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """Send one consent-confirmed lead message by SMS + WhatsApp after explicit approval."""
    try:
        return service.send_approved_phone_outreach(
            lead_key=payload.lead_key,
            message=payload.message,
            approved=payload.approved,
            recipient_opted_in=payload.recipient_opted_in,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PhoneOutreachSendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/outreach/check-replies", response_model=ReplyCheckResponseDTO, tags=["Outreach"])
def check_outreach_replies(service: OutreachService = Depends(get_outreach_service)) -> dict:
    """Check Gmail INBOX via IMAP and update MongoDB sent_mail & lead statuses."""
    try:
        return service.check_replies()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (imaplib.IMAP4.error, OSError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/api/outreach/sent", response_model=SentMailListResponseDTO, tags=["Outreach"])
def list_sent_mail(
    limit: int = Query(default=50, ge=1, le=200),
    repo: SentMailRepository = Depends(get_sent_repo),
) -> dict:
    """Return sent email summary and recent tracking records from MongoDB."""
    return {
        "summary": repo.count_summary(),
        "items": [serialize_sent_item(item) for item in repo.list_recent(limit=limit)],
    }


@router.get("/api/outreach/followups", response_model=FollowupsResponseDTO, tags=["Outreach"])
def list_due_followups(
    after_days: int = Query(default=3, ge=1, le=365),
    service: OutreachService = Depends(get_outreach_service),
) -> dict:
    """List unreplied sent emails that are at least `after_days` old."""
    return service.list_due_followups(after_days=after_days)


@router.get("/api/playbooks", response_model=list[PlaybookDTO], tags=["Playbooks"])
def list_playbooks(repo: PlaybookRepository = Depends(get_playbook_repo)) -> list[dict]:
    """Return stored Closer scripts, pricing anchors, and B2B positioning notes from MongoDB."""
    return repo.list_all()
