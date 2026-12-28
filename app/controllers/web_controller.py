"""HTML View controller serving the Jinja2 dashboard directly from MongoDB."""

from pathlib import Path
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config.settings import Settings
from app.controllers.api_controller import (
    get_lead_repo,
    get_pph_repo,
    get_sent_repo,
    get_settings_dep,
)
from app.models.repositories import LeadRepository, PphRepository, SentMailRepository
from app.views.serializers import serialize_lead, serialize_proposal

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "views" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(include_in_schema=False)


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    lead_repo: LeadRepository = Depends(get_lead_repo),
    pph_repo: PphRepository = Depends(get_pph_repo),
    sent_repo: SentMailRepository = Depends(get_sent_repo),
):
    lead_summary = lead_repo.count_summary()
    sent_summary = sent_repo.count_summary()
    leads = [serialize_lead(d) for d in lead_repo.list_leads(limit=150)]
    proposals = [serialize_proposal(p) for p in pph_repo.list_proposals(limit=50)]

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "app_name": settings.app_name,
            "version": settings.app_version,
            "db_name": settings.mongo_db_name,
            "lead_summary": lead_summary,
            "sent_summary": sent_summary,
            "leads": leads,
            "proposals": proposals,
        },
    )
