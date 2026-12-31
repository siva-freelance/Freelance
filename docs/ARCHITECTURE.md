# Architecture Decision Record — FastAPI MVC Platform

## 1. Context & Constraints
- Existing prototype scripts (`src/`) remain preserved untouched alongside `test/test_freelance_client_finder.py`.
- Requirements: strict MVC separation under `app/`, FastAPI REST API + Jinja2 dashboard, `pyproject.toml` + Python `tomllib` config alongside `.env`, zero CSV intermediate files, and card-free external discovery (`OSM Overpass + Photon`, optional `GEOAPIFY_API_KEY`).

## 2. Architecture & Endpoints
- **Database (`app/models/database.py`, `repositories.py`):** Direct MongoDB Atlas (`freelance_outreach`) with collections `leads`, `pph_projects`, `pph_proposals`, `sent_mail`, `playbooks`, `ideas`, and `local_leadgen_sites`. Missing `MONGO_STRING` raises `DatabaseUnavailableError(PyMongoError)` so API routes degrade uniformly to `503 JSON`.
- **Unified Zero-Param Search (`GET /api/search`):** Syncs `mdFiles/`, scans all 16 `SOURCE_CATALOG` sites (live PeoplePerHour, Twine, We Work Remotely public programming/full-stack RSS, Y Combinator `yc-oss/api`, optional OAuth tokens, and explicit status for Cloudflare/login boards), runs card-free OSM Overpass + Photon local business discovery + public email extraction across configured cities, generates tailored `<80`-word email templates for every lead in MongoDB lacking one, and returns combined results.
- **Respective Client Send (`POST /api/search/send`):** Previews (`approved=false` default even on empty body) or atomically sends stored template emails (`Not Sent -> Sending -> Sent`) to eligible clients via Gmail SMTP when `approved=true` (supports `{lead_key}`, optional `{batch}`, or all ready DB leads).
- **Phone Outreach (`POST /api/outreach/send-phone-approved`):** Sends one opted-in lead's reviewed message over SMS and WhatsApp via Twilio only with explicit approval, `X-Outreach-Key`, and configured sender credentials; records send/partial/failure status to prevent duplicate attempts. Set `TWILIO_WHATSAPP_CONTENT_SID` to use an approved WhatsApp template for business-initiated messages; without it, WhatsApp uses the free-form message body and is subject to Twilio's active conversation-window rules.
- **Startup Idea Pipeline (`POST` / `GET` / `PATCH /api/getIdea`):** 5-step Problem → TrustMRR comps → Flippa valuation bands → IdeaBrowser trends → Validation tracker stored in `ideas`.
- **Local Lead-Gen Pipeline (`POST` / `GET` / `PATCH /api/localLeadGen`):** 6-step US town+service rank-and-rent planner & Q&A page generator stored in `local_leadgen_sites` with mandatory connector disclosure and `no_fake_gbp_listing=True` guardrails (`$1,000/mo -> $10,000` in 10 months).
- **Safe Outreach & Jobs (`GET`/`POST`/`PATCH /api/leads*`, `/api/outreach/*`, `/api/jobs/import`, `/api/jobs/proposals`, `/api/playbooks`):** Atomic claims, recipient guardrails, batched follow-up status lookup, SSRF-safe HTTP client (`app/services/http_client.py`), and structured JSON correlation logs (`X-Request-ID`).

## 3. Redundant Endpoints Pruned
- Removed `/api/pph/*`, `/api/jobs/scan`, `/api/sources`, `/api/leads/sync-md`, `/api/search/all`, `/api/search/leads`, and `job_scan_scheduler.py`.

## 4. Render 24/7 Discovery & Container Deployment
- **Expanded Open Client & Maps Pipeline (`app/services/business_search_service.py`):** Rotates `search_cities × search_business_types` slices via persistent MongoDB cursor (`agent_search_cursor`), crawls at most 1 same-origin `/contact` subpage for missing emails, and pulls keyless open directories (`Remotive`, `Arbeitnow`, `HN Algolia`, `US CMS NPI Registry`) while preserving `SOURCE_CATALOG` (`16`).
- **24/7 Scheduler & Worker CLI (`app/services/scheduler_service.py`, `app/search_worker.py`):** Lock-guarded background loop (`ENABLE_BACKGROUND_SEARCH`, `SEARCH_INTERVAL_MINUTES`) inside FastAPI lifespan plus standalone `python -m app.search_worker --once|--watch` CLI.
- **Render Container (`Dockerfile`, `render.yaml`, `app/render_entry.py`):** Multi-stage Node 22 + Python 3.12 build staging Render Secret Files (`/etc/secrets/.env`) cleanly for non-root `appuser` and binding `0.0.0.0:$PORT`.
