# Architecture Decision Record — FastAPI MVC Platform

## 1. Context & Constraints
- Existing prototype scripts (`src/`) split pipeline state across CSV exports, SQLite (`freelance_clients.sqlite3`), and MongoDB Atlas (`freelance_outreach`).
- Requirements: strict MVC separation, FastAPI REST API + browser dashboard, `pyproject.toml` + Python `tomllib` config alongside `.env` secrets, zero CSV intermediate files, and full preservation of existing `src/` and `test/` scripts.

## 2. Options Considered
1. **MongoDB Atlas primary (`freelance_outreach`) + FastAPI MVC (Chosen):** Consolidates all leads, PPH proposals, sent-mail tracking, and closer playbooks in one schema-flexible store while running PPH scans directly into MongoDB.
2. **SQLite primary (`freelance_clients.sqlite3`) + FastAPI MVC:** Works offline, but requires syncing back to Atlas and lacks unified records for `enterprise_b2b`, `local_smb_batch1`, and `playbooks`.

## 3. Decision & Trade-Offs
- **Configuration:** Non-secret runtime defaults (timeouts, retry counts, DB name, SMTP/IMAP hosts) live in `pyproject.toml` under `[tool.freelance_app]` parsed via Python 3.15's built-in `tomllib`; credentials stay strictly in `.env`.
- **MVC Boundaries:**
  - `app/models/`: Strict Pydantic DTOs (`dtos.py` / `schemas.py`) with `extra="forbid"` and country/project-type normalizers, connection lifecycle (`database.py`), and MongoDB repositories (`repositories.py`). No HTTP or transport logic.
  - `app/services/`: Business rules (`pph_service.py` scanning PeoplePerHour + Twine with partial-source resilience and manual JSON DTO import, `outreach_service.py`, `md_sync_service.py`) with bounded timeouts, exponential backoff + jitter, idempotent upserts, and recipient guardrails.
  - `app/views/`: Presentation serializers and Jinja2 dashboard template (`dashboard.html`).
  - `app/controllers/`: Thin FastAPI REST (`api_controller.py`) and HTML (`web_controller.py`) routers.
- **Trade-off:** Requires network reachability to MongoDB Atlas for live persistence; `/health` reports `degraded` cleanly if Atlas is unreachable instead of crashing startup.

## 4. Failure Modes & Mitigations
- **Atlas unreachable at boot:** `lifespan` catches `PyMongoError`, logs structured warning, and `/health` surfaces `mongo_connected: false`.
- **External API flakiness (PeoplePerHour):** Bounded 20s timeout + max 3 attempts with exponential backoff and jitter.
- **Accidental bulk emailing:** `/api/outreach/send` defaults `dry_run: true` and skips flagged/invalid/compliance-only emails (`validate_recipient`).
- **Duplicate writes:** Unique indexes on `leads.lead_key`, `pph_projects.project_url`, `pph_proposals.project_url`, and `sent_mail.message_id`.
