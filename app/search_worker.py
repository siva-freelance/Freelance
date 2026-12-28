"""Standalone worker CLI (`python -m app.search_worker`) for Render Cron Jobs and 24/7 watch loops."""

import argparse
import json
import logging
import signal
import sys
import threading
from typing import Any, Callable

from pymongo.errors import PyMongoError

from app.config.settings import Settings, get_settings
from app.models.database import MongoManager
from app.models.repositories import LeadRepository, PlaybookRepository, PphRepository
from app.services.business_search_service import BusinessSearchService
from app.services.correlation import log_event
from app.services.md_sync_service import MdSyncService
from app.services.pph_service import PphService

logger = logging.getLogger("freelance_mvc")


def execute_unified_search(
    settings: Settings | None = None,
    *,
    full_rotation: bool = False,
) -> dict[str, Any]:
    """Run one end-to-end discovery & email-drafting cycle directly against MongoDB."""
    cfg = settings or get_settings()
    mongo = MongoManager(cfg)
    try:
        db = mongo.connect()
        mongo.ensure_indexes()
        lead_repo = LeadRepository(db)
        pph_repo = PphRepository(db)
        playbook_repo = PlaybookRepository(db)
        md_svc = MdSyncService(md_dir=cfg.root_dir / "mdFiles", lead_repo=lead_repo)
        pph_svc = PphService(settings=cfg, repo=pph_repo, lead_repo=lead_repo)
        biz_svc = BusinessSearchService(
            settings=cfg,
            lead_repo=lead_repo,
            playbook_repo=playbook_repo,
        )
        return biz_svc.run_unified_search(
            pph_service=pph_svc,
            md_sync_service=md_svc,
            full_rotation=full_rotation,
        )
    finally:
        mongo.close()


def run_worker_once(
    settings: Settings | None = None,
    *,
    full_rotation: bool = True,
    search_runner: Callable[[bool], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Invoke one search pass via injected runner or MongoDB-backed execution."""
    if search_runner is not None:
        return search_runner(full_rotation)
    return execute_unified_search(settings, full_rotation=full_rotation)


def build_parser(default_interval_minutes: int = 60) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run unified multi-site, OpenStreetMap, and US directory lead search into MongoDB.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single search pass and exit (default).")
    mode.add_argument("--watch", action="store_true", help="Continuously loop 24/7 on --interval-minutes.")
    parser.add_argument(
        "--interval-minutes",
        type=int,
        default=max(1, default_interval_minutes),
        help="Minutes between background search runs in --watch mode.",
    )
    parser.add_argument(
        "--full-rotation",
        action="store_true",
        help="Scan every configured city x business_type pair in one run instead of rotating slice.",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner_override: Callable[[bool], dict[str, Any]] | None = None,
) -> int:
    """CLI entrypoint returning exit code 0 on success or 1 on fatal DB/config failure."""
    if not logging.getLogger("freelance_mvc").handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger("freelance_mvc").addHandler(handler)
    logging.getLogger("freelance_mvc").setLevel(logging.INFO)

    cfg = get_settings()
    args = build_parser(default_interval_minutes=cfg.search_interval_minutes).parse_args(argv)
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    if not args.watch:
        try:
            out = run_worker_once(cfg, full_rotation=bool(args.full_rotation), search_runner=runner_override)
        except (PyMongoError, ValueError, OSError, RuntimeError) as exc:
            log_event(logger, "worker_once_failed", level=logging.ERROR, error=type(exc).__name__)
            return 1
        print(
            json.dumps({
                "status": "ok",
                "proposals_saved": int(out.get("proposals_saved") or 0),
                "local_leads_discovered": int(out.get("local_leads_discovered") or 0),
                "total_leads_saved": int(out.get("total_leads_saved") or 0),
                "templates_generated": int(out.get("templates_generated") or 0),
                "emailable_ready_count": int(out.get("emailable_ready_count") or 0),
            })
        )
        return 0

    wait_seconds = max(60, int(args.interval_minutes) * 60)
    while not stop_event.is_set():
        try:
            out = run_worker_once(cfg, full_rotation=bool(args.full_rotation), search_runner=runner_override)
            log_event(
                logger,
                "worker_cycle_completed",
                total_leads_saved=int(out.get("total_leads_saved") or 0),
                proposals_saved=int(out.get("proposals_saved") or 0),
                templates_generated=int(out.get("templates_generated") or 0),
            )
        except (PyMongoError, ValueError, OSError, RuntimeError) as exc:
            log_event(logger, "worker_cycle_failed", level=logging.ERROR, error=type(exc).__name__)
        if stop_event.wait(wait_seconds):
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
