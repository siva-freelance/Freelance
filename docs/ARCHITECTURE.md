# Architecture Decision Record — FastAPI MVC Platform

## 1. Context & Constraints
- Existing prototype scripts (`src/`) remain preserved untouched alongside `test/test_freelance_client_finder.py`.
- Requirements: strict MVC separation under `app/`, FastAPI REST API + Jinja2 dashboard, `pyproject.toml` + Python `tomllib` config alongside `.env`, zero CSV intermediate files, and card-free external discovery (`OSM Overpass + Photon`, optional `GEOAPIFY_API_KEY`).

## 2. Architecture & Endpoints
- **Database (`app/models/database.py`, `repositories.py`):** Direct MongoDB Atlas (`freelance_outreach`) with collections `leads`, `pph_projects`, `pph_proposals`, `sent_mail`, `playbooks`, `ideas`, and `local_leadgen_sites`. Missing `MONGO_STRING` raises `DatabaseUnavailableError(PyMongoError)` so API routes degrade uniformly to `503 JSON`.
- **Unified Zero-Param Search (`GET /api/search`):** Syncs `mdFiles/`, scans all 16 `SOURCE_CATALOG` sites (live PeoplePerHour, Twine, We Work Remotely public programming/full-stack RSS, Y Combinator `yc-oss/api`, optional OAuth tokens, and explicit status for Cloudflare/login boards), runs card-free OSM Overpass + Photon local business discovery + public email extraction across configured cities, generates tailored `<80`-word email templates for every lead in MongoDB lacking one, and returns combined results.
- **Respective Client Send (`POST /api/search/send`):** Previews (`approved=false` default even on empty body) or atomically sends stored template emails (`Not Sent -> Sending -> Sent`) to eligible clients via Gmail SMTP when `approved=true` (supports `{lead_key}`, optional `{batch}`, or all ready DB leads).
- **Startup Idea Pipeline (`POST` / `GET` / `PATCH /api/getIdea`):** 5-step Problem → TrustMRR comps → Flippa valuation bands → IdeaBrowser trends → Validation tracker stored in `ideas`.
- **Local Lead-Gen Pipeline (`POST` / `GET` / `PATCH /api/localLeadGen`):** 6-step US town+service rank-and-rent planner & Q&A page generator stored in `local_leadgen_sites` with mandatory connector disclosure and `no_fake_gbp_listing=True` guardrails (`$1,000/mo -> $10,000` in 10 months).
- **Safe Outreach & Jobs (`GET`/`POST`/`PATCH /api/leads*`, `/api/outreach/*`, `/api/jobs/import`, `/api/jobs/proposals`, `/api/playbooks`):** Atomic claims, recipient guardrails, batched follow-up status lookup, SSRF-safe HTTP client (`app/services/http_client.py`), and structured JSON correlation logs (`X-Request-ID`).

## 3. Redundant Endpoints Pruned
- Removed `/api/pph/*`, `/api/jobs/scan`, `/api/sources`, `/api/leads/sync-md`, `/api/search/all`, `/api/search/leads`, and `job_scan_scheduler.py`.
