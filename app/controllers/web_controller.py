"""HTML View controller serving the Jinja2 dashboard directly from MongoDB."""

from pathlib import Path
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pymongo.errors import PyMongoError

from app.config.settings import Settings
from app.controllers.api_controller import get_mongo_dep, get_settings_dep
from app.models.database import MongoManager
from app.models.repositories import LeadRepository, PphRepository, SentMailRepository
from app.views.serializers import serialize_lead, serialize_proposal

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "views" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(include_in_schema=False)


def get_dashboard_repos(
    mongo: MongoManager = Depends(get_mongo_dep),
) -> tuple[LeadRepository | None, PphRepository | None, SentMailRepository | None, str]:
    """Resolve dashboard repositories, returning an error banner label instead of raising 503 on HTML routes."""
    try:
        db = mongo.connect()
        return LeadRepository(db), PphRepository(db), SentMailRepository(db), ""
    except (PyMongoError, ValueError) as exc:
        return None, None, None, f"Database unavailable ({type(exc).__name__})"


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    repos=Depends(get_dashboard_repos),
):
    lead_repo, pph_repo, sent_repo, db_error = repos
    if lead_repo is None or pph_repo is None or sent_repo is None:
        lead_summary = {"total": 0, "by_batch": {}, "by_status": {}}
        sent_summary = {"total": 0, "replied": 0, "awaiting": 0}
        leads = []
        proposals = []
        actionable_proposal_count = 0
    else:
        try:
            lead_summary = lead_repo.count_summary()
            sent_summary = sent_repo.count_summary()
            leads = [serialize_lead(d) for d in lead_repo.list_leads(limit=150)]
            proposals = [serialize_proposal(p) for p in pph_repo.list_proposals(limit=50)]
            actionable_proposal_count = pph_repo.count_proposals(actionable_only=True)
        except (PyMongoError, ValueError) as exc:
            db_error = f"Database unavailable ({type(exc).__name__})"
            lead_summary = {"total": 0, "by_batch": {}, "by_status": {}}
            sent_summary = {"total": 0, "replied": 0, "awaiting": 0}
            leads = []
            proposals = []
            actionable_proposal_count = 0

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
            "actionable_proposal_count": actionable_proposal_count,
        },
    )
