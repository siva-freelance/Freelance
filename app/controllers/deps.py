"""Shared FastAPI dependencies for REST and HTML controllers."""

from fastapi import Depends, Request

from app.config.settings import Settings
from app.models.database import MongoManager
from app.models.repositories import (
    IdeaRepository,
    LeadRepository,
    LocalLeadGenRepository,
    PlaybookRepository,
    PphRepository,
    SentMailRepository,
)
from app.services.business_search_service import BusinessSearchService
from app.services.idea_service import IdeaService
from app.services.local_leadgen_service import LocalLeadGenService
from app.services.md_sync_service import MdSyncService
from app.services.outreach_service import OutreachService
from app.services.pph_service import PphService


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


def get_idea_repo(mongo: MongoManager = Depends(get_mongo_dep)) -> IdeaRepository:
    return IdeaRepository(mongo.connect())


def get_leadgen_repo(mongo: MongoManager = Depends(get_mongo_dep)) -> LocalLeadGenRepository:
    return LocalLeadGenRepository(mongo.connect())


def get_pph_service(
    settings: Settings = Depends(get_settings_dep),
    repo: PphRepository = Depends(get_pph_repo),
    lead_repo: LeadRepository = Depends(get_lead_repo),
) -> PphService:
    return PphService(settings=settings, repo=repo, lead_repo=lead_repo)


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


def get_business_search_service(
    settings: Settings = Depends(get_settings_dep),
    lead_repo: LeadRepository = Depends(get_lead_repo),
    playbook_repo: PlaybookRepository = Depends(get_playbook_repo),
) -> BusinessSearchService:
    return BusinessSearchService(settings=settings, lead_repo=lead_repo, playbook_repo=playbook_repo)


def get_idea_service(
    settings: Settings = Depends(get_settings_dep),
    repo: IdeaRepository = Depends(get_idea_repo),
) -> IdeaService:
    return IdeaService(settings=settings, repo=repo)


def get_leadgen_service(
    settings: Settings = Depends(get_settings_dep),
    repo: LocalLeadGenRepository = Depends(get_leadgen_repo),
    biz_search: BusinessSearchService = Depends(get_business_search_service),
) -> LocalLeadGenService:
    return LocalLeadGenService(settings=settings, repo=repo, business_search=biz_search)


def collect_health_counts(mongo: MongoManager) -> dict[str, int]:
    """Verify MongoDB reachability and gather collection counts via repositories."""
    mongo.ping()
    db = mongo.connect()
    return {
        "leads": LeadRepository(db).count_total(),
        "pph_projects": PphRepository(db).count_projects(),
        "pph_proposals": PphRepository(db).count_proposals(),
        "sent_mail": SentMailRepository(db).count_summary()["total"],
        "playbooks": PlaybookRepository(db).count_total(),
        "ideas": IdeaRepository(db).count_total(),
        "local_leadgen_sites": LocalLeadGenRepository(db).count_total(),
    }
