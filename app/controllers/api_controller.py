"""FastAPI dependency container and REST API controller using validated DTOs."""

from datetime import datetime, timezone
import imaplib
import smtplib
from urllib.error import HTTPError, URLError

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pymongo.errors import PyMongoError

from app.config.settings import Settings
from app.models.database import MongoManager
from app.models.dtos import (
    HealthResponseDTO,
    JobProposalDTO,
    JobScanRequestDTO,
    JobScanResponseDTO,
    LeadCreateDTO,
    LeadResponseDTO,
    LeadStatusUpdateDTO,
    ManualProjectsImportRequestDTO,
    ManualProjectsImportResponseDTO,
    MdSyncResponseDTO,
    ReplyCheckResponseDTO,
    SendBatchRequestDTO,
    SendBatchResponseDTO,
    SourceCatalogItemDTO,
)
from app.models.repositories import LeadRepository, PlaybookRepository, PphRepository, SentMailRepository
from app.services.md_sync_service import MdSyncService
from app.services.outreach_service import OutreachService
from app.services.pph_service import PphService
from app.views.serializers import serialize_lead, serialize_proposal

router = APIRouter()


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_mongo_dep(request: Request) -> MongoManager:
    return request.app.state.mongo


def get_lead_repo(mongo: MongoManager = Depends(get_mongo_dep)) -> LeadRepository:
    return LeadRepository(mongo.connect())


def get_pph_repo(mongo: MongoManager = Depends(get_mongo_dep)) -> PphRepository:
    return PphRepository(mongo.connect())


def get_sent_repo(mongo: MongoManager = Depends(get_mongo_dep)) -> SentMailRepository:
    return SentMailRepository(mongo.connect())


def get_playbook_repo(mongo: MongoManager = Depends(get_mongo_dep)) -> PlaybookRepository:
    return PlaybookRepository(mongo.connect())


def get_pph_service(
    settings: Settings = Depends(get_settings_dep),
    repo: PphRepository = Depends(get_pph_repo),
) -> PphService:
    return PphService(settings=settings, repo=repo)


def get_outreach_service(
    settings: Settings = Depends(get_settings_dep),
    lead_repo: LeadRepository = Depends(get_lead_repo),
    sent_repo: SentMailRepository = Depends(get_sent_repo),
) -> OutreachService:
    return OutreachService(settings=settings, lead_repo=lead_repo, sent_repo=sent_repo)


def get_md_sync_service(
    settings: Settings = Depends(get_settings_dep),
    lead_repo: LeadRepository = Depends(get_lead_repo),
) -> MdSyncService:
    return MdSyncService(md_dir=settings.root_dir / "mdFiles", lead_repo=lead_repo)


@router.get("/health", response_model=HealthResponseDTO, tags=["System"])
def health(
    settings: Settings = Depends(get_settings_dep),
    mongo: MongoManager = Depends(get_mongo_dep),
) -> HealthResponseDTO:
    """Readiness probe checking MongoDB connectivity and collection counts."""
    try:
        mongo.ping()
        db = mongo.connect()
        counts = {
            "leads": db["leads"].count_documents({}),
            "pph_projects": db["pph_projects"].count_documents({}),
            "pph_proposals": db["pph_proposals"].count_documents({}),
            "sent_mail": db["sent_mail"].count_documents({}),
            "playbooks": db["playbooks"].count_documents({}),
        }
        return HealthResponseDTO(
            status="ok",
            app_name=settings.app_name,
            version=settings.app_version,
            environment=settings.app_env,
            mongo_connected=True,
            counts=counts,
        )
    except (PyMongoError, ValueError) as exc:
        return HealthResponseDTO(
            status="degraded",
            app_name=settings.app_name,
            version=settings.app_version,
            environment=settings.app_env,
            mongo_connected=False,
            error=type(exc).__name__,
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
    repo: LeadRepository = Depends(get_lead_repo),
) -> dict:
    """Create or idempotently update a lead directly in MongoDB."""
    lead_key = payload.lead_key or f"{payload.batch}:{payload.rank or payload.name.lower().replace(' ', '_')}"
    doc = {
        "lead_key": lead_key,
        "batch": payload.batch,
        "segment": payload.segment,
        "rank": payload.rank,
        "name": payload.name,
        "location": payload.location,
        "category": payload.category,
        "channel": payload.channel,
        "email": payload.email,
        "email_status": payload.email_status,
        "phone_or_social": payload.phone_or_social,
        "website_or_link": payload.website_or_link,
        "problems": payload.problems,
        "message_ready": "Y" if payload.email_body else "N",
        "email_subject": payload.email_subject,
        "email_body": payload.email_body,
        "offer_anchor": payload.offer_anchor,
        "status": "Not Sent",
        "next_step": payload.next_step,
        "imported_at": datetime.now(timezone.utc).isoformat(),
    }
    saved = repo.upsert_one(doc)
    return serialize_lead(saved)


@router.patch("/api/leads/{lead_key}/status", response_model=LeadResponseDTO, tags=["Leads"])
def update_lead_status(
    lead_key: str,
    payload: LeadStatusUpdateDTO,
    repo: LeadRepository = Depends(get_lead_repo),
) -> dict:
    """Update a lead's pipeline status and notes."""
    fields: dict[str, str] = {"status": payload.status}
    if payload.reply_notes is not None:
        fields["reply_notes"] = payload.reply_notes
    if payload.next_step is not None:
        fields["next_step"] = payload.next_step
    updated = repo.update_fields(lead_key, fields)
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Lead '{lead_key}' not found.")
    return serialize_lead(updated)


@router.post("/api/leads/sync-md", response_model=MdSyncResponseDTO, tags=["Leads"])
def sync_md_leads(service: MdSyncService = Depends(get_md_sync_service)) -> dict:
    """Parse mdFiles/ lead markdown batches straight into MongoDB (no CSV)."""
    return service.sync_all()


@router.get("/api/sources", response_model=list[SourceCatalogItemDTO], tags=["Job Discovery"])
def list_discovery_sources(service: PphService = Depends(get_pph_service)) -> list[SourceCatalogItemDTO]:
    """Return automatic and manual freelance platform catalog."""
    return service.get_source_catalog()


@router.post("/api/jobs/scan", response_model=JobScanResponseDTO, tags=["Job Discovery"])
@router.post("/api/pph/scan", response_model=JobScanResponseDTO, tags=["PeoplePerHour"])
def scan_job_sources(
    payload: JobScanRequestDTO,
    service: PphService = Depends(get_pph_service),
) -> JobScanResponseDTO:
    """Scan PeoplePerHour and/or Twine UK/US freelance jobs directly into MongoDB."""
    try:
        return service.scan_and_store(request=payload)
    except (HTTPError, URLError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/jobs/import", response_model=ManualProjectsImportResponseDTO, tags=["Job Discovery"])
def import_manual_jobs(
    payload: ManualProjectsImportRequestDTO,
    service: PphService = Depends(get_pph_service),
) -> ManualProjectsImportResponseDTO:
    """Validate and import manually collected projects directly to MongoDB (replaces CSV import)."""
    return service.import_manual_projects(payload)


@router.get("/api/jobs/proposals", response_model=list[JobProposalDTO], tags=["Job Discovery"])
@router.get("/api/pph/proposals", response_model=list[JobProposalDTO], tags=["PeoplePerHour"])
def list_job_proposals(
    tier: str | None = Query(default=None),
    source: str | None = Query(default=None),
    country: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    service: PphService = Depends(get_pph_service),
) -> list[dict]:
    """Fetch scored freelance proposals directly from MongoDB with optional filters."""
    return [serialize_proposal(p) for p in service.list_proposals(tier=tier, source=source, country=country, limit=limit)]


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
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (smtplib.SMTPException, OSError) as exc:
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


@router.get("/api/outreach/sent", tags=["Outreach"])
def list_sent_mail(
    limit: int = Query(default=50, ge=1, le=200),
    repo: SentMailRepository = Depends(get_sent_repo),
) -> dict:
    """Return sent email summary and recent tracking records from MongoDB."""
    return {"summary": repo.count_summary(), "items": repo.list_recent(limit=limit)}


@router.get("/api/playbooks", tags=["Playbooks"])
def list_playbooks(repo: PlaybookRepository = Depends(get_playbook_repo)) -> list[dict]:
    """Return stored Closer scripts, pricing anchors, and B2B positioning notes from MongoDB."""
    return repo.list_all()
