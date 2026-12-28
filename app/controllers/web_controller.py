"""HTML View controller serving compiled Angular SPA assets cleanly with lazy Jinja2 fallback."""

from pathlib import Path
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from pymongo.errors import PyMongoError

from app.config.settings import Settings
from app.controllers.deps import get_mongo_dep, get_settings_dep
from app.models.database import MongoManager
from app.models.repositories import (
    IdeaRepository,
    LeadRepository,
    LocalLeadGenRepository,
    PlaybookRepository,
    PphRepository,
    SentMailRepository,
)
from app.services.pph_service import build_source_catalog
from app.views.serializers import (
    serialize_idea,
    serialize_lead,
    serialize_local_leadgen,
    serialize_playbook,
    serialize_proposal,
    serialize_sent_item,
)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "views" / "templates"
FRONTEND_DIST_DIR = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist" / "freelance-ui" / "browser"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(include_in_schema=False)


def get_frontend_dist_dir() -> Path:
    """Resolve compiled Angular browser bundle path (overridable in tests)."""
    return FRONTEND_DIST_DIR


def get_dashboard_repos(
    mongo: MongoManager = Depends(get_mongo_dep),
) -> tuple[LeadRepository | None, PphRepository | None, SentMailRepository | None, str]:
    """Resolve core dashboard repositories, returning an error banner label instead of raising 503 on HTML routes."""
    try:
        db = mongo.connect()
        return LeadRepository(db), PphRepository(db), SentMailRepository(db), ""
    except (PyMongoError, ValueError) as exc:
        return None, None, None, f"Database unavailable ({type(exc).__name__})"


def get_dashboard_extras(
    mongo: MongoManager = Depends(get_mongo_dep),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Safely load ideas, local lead-gen plans, and playbooks for the fallback dashboard UI."""
    try:
        db = mongo.connect()
        ideas_col = db["ideas"]
        if not hasattr(ideas_col, "find"):
            return [], [], []
        ideas = [serialize_idea(d) for d in IdeaRepository(db).list_all(limit=50)]
        leadgen_sites = [serialize_local_leadgen(d) for d in LocalLeadGenRepository(db).list_all(limit=50)]
        playbooks = [serialize_playbook(d) for d in PlaybookRepository(db).list_all()]
        return ideas, leadgen_sites, playbooks
    except (PyMongoError, ValueError, AttributeError, TypeError):
        return [], [], []


def _render_jinja_fallback(
    request: Request,
    settings: Settings,
    repos: tuple[LeadRepository | None, PphRepository | None, SentMailRepository | None, str],
    extras: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
) -> HTMLResponse:
    lead_repo, pph_repo, sent_repo, db_error = repos
    ideas, leadgen_sites, playbooks = extras
    source_catalog = [s.model_dump() for s in build_source_catalog(settings)]

    if lead_repo is None or pph_repo is None or sent_repo is None:
        lead_summary = {"total": 0, "by_batch": {}, "by_status": {}}
        sent_summary = {"total": 0, "replied": 0, "awaiting": 0}
        leads: list[dict[str, Any]] = []
        proposals: list[dict[str, Any]] = []
        sent_items: list[dict[str, Any]] = []
        actionable_proposal_count = 0
    else:
        try:
            lead_summary = lead_repo.count_summary()
            sent_summary = sent_repo.count_summary()
            leads = [serialize_lead(d) for d in lead_repo.list_leads(limit=300)]
            proposals = [serialize_proposal(p) for p in pph_repo.list_proposals(limit=100)]
            sent_items = [serialize_sent_item(s) for s in sent_repo.list_recent(limit=50)]
            actionable_proposal_count = pph_repo.count_proposals(actionable_only=True)
        except (PyMongoError, ValueError) as exc:
            db_error = f"Database unavailable ({type(exc).__name__})"
            lead_summary = {"total": 0, "by_batch": {}, "by_status": {}}
            sent_summary = {"total": 0, "replied": 0, "awaiting": 0}
            leads = []
            proposals = []
            sent_items = []
            actionable_proposal_count = 0

    emailable_ready_count = sum(
        1
        for d in leads
        if d.get("status") == "Not Sent"
        and d.get("email")
        and "@" in d.get("email", "")
        and d.get("email_body")
        and d.get("email_subject")
    )

    dashboard_payload = {
        "leads": leads,
        "proposals": proposals,
        "ideas": ideas,
        "leadgen_sites": leadgen_sites,
        "playbooks": playbooks,
        "sent_items": sent_items,
        "source_catalog": source_catalog,
        "lead_summary": lead_summary,
        "sent_summary": sent_summary,
    }

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "app_name": settings.app_name,
            "version": settings.app_version,
            "db_name": settings.mongo_db_name,
            "db_error": db_error,
            "lead_summary": lead_summary,
            "sent_summary": sent_summary,
            "leads": leads,
            "proposals": proposals,
            "ideas": ideas,
            "leadgen_sites": leadgen_sites,
            "source_catalog": source_catalog,
            "actionable_proposal_count": actionable_proposal_count,
            "emailable_ready_count": emailable_ready_count,
            "dashboard_payload": dashboard_payload,
        },
    )


def _serve_dist_file(rel_path: str, frontend_dir: Path) -> FileResponse:
    base = frontend_dir.resolve()
    if not base.is_dir():
        raise HTTPException(status_code=404, detail="Not Found")
    candidate = (base / rel_path).resolve()
    if candidate.is_relative_to(base) and candidate.is_file():
        return FileResponse(candidate)
    raise HTTPException(status_code=404, detail="Not Found")


@router.get("/")
def dashboard(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    mongo: MongoManager = Depends(get_mongo_dep),
    frontend_dir: Path = Depends(get_frontend_dist_dir),
):
    """Serve compiled Angular SPA without touching MongoDB, falling back lazily to Jinja2 if unbuilt."""
    index_file = frontend_dir / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)

    overrides = request.app.dependency_overrides
    repos_fn = overrides.get(get_dashboard_repos)
    extras_fn = overrides.get(get_dashboard_extras)
    repos = repos_fn() if repos_fn is not None else get_dashboard_repos(mongo)
    extras = extras_fn() if extras_fn is not None else get_dashboard_extras(mongo)
    return _render_jinja_fallback(request, settings, repos, extras)


@router.get("/assets/{asset_path:path}")
def serve_angular_nested_asset(
    asset_path: str,
    frontend_dir: Path = Depends(get_frontend_dist_dir),
):
    """Serve nested compiled Angular assets under /assets/ safely."""
    return _serve_dist_file(f"assets/{asset_path}", frontend_dir)


@router.get("/media/{asset_path:path}")
def serve_angular_media_asset(
    asset_path: str,
    frontend_dir: Path = Depends(get_frontend_dist_dir),
):
    """Serve Angular application builder CSS media assets under /media/ safely."""
    return _serve_dist_file(f"media/{asset_path}", frontend_dir)


@router.get("/{asset_file}")
def serve_angular_root_asset(
    asset_file: str,
    frontend_dir: Path = Depends(get_frontend_dist_dir),
):
    """Safely serve root-level compiled Angular JS/CSS/icon bundles without catching /api/* routes."""
    if not asset_file or asset_file in {"api", "health", "docs", "openapi.json", "redoc"}:
        raise HTTPException(status_code=404, detail="Not Found")
    return _serve_dist_file(asset_file, frontend_dir)
