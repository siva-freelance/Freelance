# Unified Search, Bugfixes, `getIdea`, and `localLeadGen` Implementation Plan

> **For agentic workers:** Executing natively task-by-task with TDD and verification before completion, followed by a fresh `superpowers:requesting-code-review` pass.

**Goal:** Fix all verified bugs in `app/`, prune redundant routes, combine all 16 `SOURCE_CATALOG` sites + `mdFiles/` into `GET /api/search/all`, add `GET /api/search/leads` (`Agent.md` via card-free OSM Overpass/Photon + optional Geoapify), and add `/api/getIdea` and `/api/localLeadGen`.

**Architecture:** Strict FastAPI MVC (`config/`, `models/`, `services/`, `controllers/`, `views/`) backed directly by MongoDB Atlas with zero CSV usage, TOML + `.env` config, explicit HTTP timeouts with backoff/cooldown, and `contextvars` structured JSON logs.

**Tech Stack:** FastAPI, Pydantic v2, PyMongo, Jinja2, Python stdlib (`urllib`, `xml.etree.ElementTree`, `html.parser`, `tomllib`), Pytest + Starlette TestClient.

**Spec:** [2026-12-28-unified-search-ideas-leadgen-design.md](file:///c:/Users/siva2/Projects/Freelance/docs/superpowers/specs/2026-12-28-unified-search-ideas-leadgen-design.md)

## Global Constraints
- Preserve `src/` and `test/test_freelance_client_finder.py` untouched; zero CSV reads/writes in `app/`.
- Zero credit-card APIs: replace `GOOGLE_PLACES_API_KEY` with free OpenStreetMap Overpass (`[out:json][timeout:25]`, descriptive `User-Agent`) + Photon + optional `GEOAPIFY_API_KEY`.
- Respect anti-bot walls: never solve or bypass Cloudflare/CAPTCHAs; mark gated `SOURCE_CATALOG` boards with actionable status & URLs.
- Enforce `Agent.md` invariants (no invented businesses, `UNVERIFIED` on unreachable probes, `<80` words, no `"Dear Sir/Madam"`, no price in message #1) and `localLeadGen` invariants (mandatory connector disclosure, `no_fake_gbp_listing=True`).
- Never expose secrets from `.env` in logs or responses (`field(repr=False)` on tokens/keys/URIs).

## Review Focus
- MongoDB docs containing explicit `None` fields (`email_subject: None`, `reply_from: None`) returning `200` on `GET /`, `GET /api/leads`, `GET /api/jobs/proposals`, and `GET /api/outreach/sent`.
- Missing `MONGO_STRING` raising `DatabaseUnavailableError(PyMongoError)` so DB routes return `503 JSON` and `X-Request-ID` headers/logs still emit on exceptions.
- Malformed `### <rank>. ...` sections in `mdFiles` (30+ lines missing `- **Subject:**`) parsing in linear time without ReDoS hang.
- `GET /api/search/all` handling partial or total HTTP failures across all 16 `SOURCE_CATALOG` entries without crashing when gated sources reject requests or `mdFiles/` succeeds independently.
- Removed endpoints (`/api/pph/*`, `/api/jobs/scan`, `/api/sources`, `/api/leads/sync-md`, `POST/DELETE /api/search/all`) returning `404`/`405` cleanly with zero broken UI buttons in `dashboard.html`.

---

### Task 1: Core Config, DB Error Handling, Correlation Logging, Repositories & Serializers
**Files:**
- Modify: `pyproject.toml`, `app/config/settings.py`, `app/models/database.py`, `app/models/dtos.py`, `app/models/repositories.py`, `app/views/serializers.py`
- Create: `app/services/correlation.py`
- Test: `test/test_mvc_app.py`

- [ ] **Step 1:** Add failing tests in `test/test_mvc_app.py` for missing `MONGO_STRING` `DatabaseUnavailableError`, `None` fields in `serialize_lead`/`serialize_proposal`/`serialize_sent_item`, `LeadRepository.get_statuses_by_keys`, `IdeaRepository`, and `LocalLeadGenRepository`.
- [ ] **Step 2:** Update `pyproject.toml`, `settings.py`, `correlation.py`, `database.py`, `dtos.py`, `repositories.py`, and `serializers.py`.
- [ ] **Step 3:** Run `.\.venv\Scripts\python.exe -m pytest test/test_mvc_app.py -v` and confirm Task 1 tests pass.

### Task 2: Fix Services (`MdSyncService` ReDoS, `OutreachService` N+1/Durability, `PphService` 16-Source Aggregator)
**Files:**
- Modify: `app/services/md_sync_service.py`, `app/services/outreach_service.py`, `app/services/pph_service.py`
- Remove unused scheduler from `app/`: delete `app/services/job_scan_scheduler.py` once no controller imports it.
- Test: `test/test_mvc_app.py`

- [ ] **Step 1:** Add failing tests for linear-time malformed markdown parsing (35+ lines), `list_due_followups` batch status lookup, `We Work Remotely` RSS parsing, `yc-oss/api` parsing, and 16-source `search_all_sources()` partial/gated isolation.
- [ ] **Step 2:** Implement linear line/section parsing in `md_sync_service.py`, batched follow-ups + post-SMTP logging/retry + `limit` early-stop in `outreach_service.py`, and 16-source `search_all_sources()` in `pph_service.py`.
- [ ] **Step 3:** Run `pytest` and verify pass.

### Task 3: Free Business Discovery (`BusinessSearchService`), `GET /api/search/leads`, `getIdea`, & `localLeadGen`
**Files:**
- Create: `app/services/business_search_service.py`, `app/services/idea_service.py`, `app/services/local_leadgen_service.py`
- Test: `test/test_mvc_app.py`

- [ ] **Step 1:** Add failing unit/service tests for Overpass+Photon+optional-Geoapify parsing & HTTP `UNVERIFIED` audit + `Agent.md` 4-section draft generation (`<80` words, no hype/price), 5-step `IdeaService`, and 6-step `LocalLeadGenService` (Top-5 rank, answer-first Q&A disclosure & no-fake-GBP invariant, `$1,000/mo` 10-month math).
- [ ] **Step 2:** Implement `business_search_service.py`, `idea_service.py`, and `local_leadgen_service.py`.
- [ ] **Step 3:** Run `pytest` and verify pass.

### Task 4: Wire Clean Controllers (`api_controller.py`, `deps.py`, `main.py`, `dashboard.html`) & End-to-End Integration Tests
**Files:**
- Modify: `app/controllers/deps.py`, `app/controllers/api_controller.py`, `app/main.py`, `app/views/templates/dashboard.html`, `test/test_mvc_app.py`, `docs/ARCHITECTURE.md`
- Remove: `app/services/job_scan_scheduler.py`

- [ ] **Step 1:** Update `test/test_mvc_app.py` to replace removed route assertions with `404`/`405` checks and add full end-to-end API tests for `GET /api/search/all`, `GET /api/search/leads`, `/api/getIdea`, `/api/localLeadGen`, missing `MONGO_STRING` `503 JSON`, `X-Request-ID` on errors, and `None`-field DB docs on `/` and `/api/leads`.
- [ ] **Step 2:** Update `deps.py`, `api_controller.py`, `main.py`, and `dashboard.html`; delete `app/services/job_scan_scheduler.py`.
- [ ] **Step 3:** Run full `.\.venv\Scripts\python.exe -m pytest -v`, dispatch fresh `superpowers:requesting-code-review` subagent, resolve any findings, run live `uvicorn` smoke checks, and finalize.
