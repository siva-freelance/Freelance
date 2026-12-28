# Unified Search, Bugfixes, `getIdea`, and `localLeadGen` Design

**Date:** 2026-12-28
**Target:** `app/` (FastAPI MVC + MongoDB Atlas, zero CSV, TOML + `.env` config)
**Preserve Untouched:** `src/` and `test/test_freelance_client_finder.py`

## 1. Goals & API Surface Cleanup

1. **Harden existing MVC app (`app/`):**
   - Fix `ReDoS` backtracking in `md_sync_service._parse_ai_startups_md`.
   - Make `views/serializers.py` (`serialize_lead`, `serialize_proposal`, `serialize_sent_item`) null-safe when MongoDB contains `None` values.
   - Raise `DatabaseUnavailableError(PyMongoError)` when `MONGO_STRING` is absent so DB routes degrade cleanly to `503 JSON` while `/` and `/health` show degraded UI/JSON.
   - Wrap `request_correlation_middleware` in `try/finally` and propagate `request_id` via `contextvars` structured JSON logging across services.
   - Fix the `1 + N` query in `OutreachService.list_due_followups` via batched `LeadRepository.get_statuses_by_keys`, improve post-SMTP `"Sending"` durability, and keep static metadata DB-free.
   - Add missing MongoDB sort indexes (`sent_mail.sent_at`, `pph_proposals.(score, title)`, `ideas`, `local_leadgen_sites`).

2. **Remove redundant endpoints & dead scheduler:**
   - Remove `/api/pph/scan`, `/api/pph/proposals`, `/api/jobs/scan`, `/api/sources`, `/api/leads/sync-md`, `POST /api/search/all`, `DELETE /api/search/all`, and `app/services/job_scan_scheduler.py`.
   - Keep `GET /`, `GET /health`, Leads (`/api/leads*`), Outreach (`/api/outreach/*`), Manual Job Import & Proposals (`/api/jobs/import`, `/api/jobs/proposals`), and Playbooks (`/api/playbooks`).

3. **Combine discovery into `GET /api/search/all` (`SOURCE_CATALOG` + `mdFiles/`):**
   - Fans out across all 16 `SOURCE_CATALOG` entries + `mdFiles/` ingestion with bounded timeouts and partial-failure isolation:
     - Live public parsers: PeoplePerHour (`window.PPHReact.initialState`), Twine (`article[data-job-id]`), We Work Remotely public RSS (`remote-programming-jobs.rss` + `remote-full-stack-programming-jobs.rss`, filtered for contract/freelance), and Y Combinator (`yc-oss/api` JSON).
     - Optional token adapters (when `.env` token configured): Reddit `r/forhire`, Freelancer.com, Product Hunt.
     - Cloudflare/login-gated boards (Fiverr, Upwork, Contra, Guru, Workana, Hubstaff Talent, Indie Hackers, LinkedIn Services, Crunchbase): reported safely with status (`auth_required` / `blocked_manual`), URL, and `POST /api/jobs/import` guidance—never bypassing anti-bot checks.
   - Persists eligible projects/proposals and MD leads to MongoDB and returns unified counts, per-source status across all 16 sources, recent proposals, and leads.

4. **Add `GET /api/search/leads` (`mdFiles/Agent.md` workflow with query params):**
   - Accepts `city`, `business_type`, `service`, `offer`, `proof`, `limit` (`1..200`), `writer_top_n`, `source_mode` (`auto` | `live_osm` | `db_only`), `persist`.
   - Uses **zero-credit-card** discovery: OpenStreetMap **Overpass API** + **Photon** geocoder + optional **Geoapify Places API** (`GEOAPIFY_API_KEY`, free 3,000/day without card) merged with matching MongoDB/`mdFiles/` leads. Never fabricates businesses.
   - Runs **Lead Hunter → Auditor** (real HTTP probe on websites with explicit timeout; unreachable checks marked `UNVERIFIED`; ranked easiest win to hardest) **→ Writer** (distinct `<80`-word drafts, no `"Dear Sir/Madam"`, no hype, no price in first message, soft yes/no close) **→ Closer** (6 objection scripts toward a 15-min call, Day 3 & Day 7 follow-ups, `Business | Problem | Message ready | Next step` table), persisted to `leads` & `playbooks`.

5. **Add `POST` / `GET` / `PATCH /api/getIdea`:**
   - 5-step problem-first venture evaluator persisted to MongoDB `ideas`: problem definition → TrustMRR comps (`TRUSTMRR_API_KEY` or `/api/ai/discovery` fallback) → Flippa profit/ARR multiple bands (`2.4x–4.5x` annual net profit / `2.0x–3.5x` ARR) + query links → IdeaBrowser trend checklist → pick/validate/build status tracking.

6. **Add `POST` / `GET` / `PATCH /api/localLeadGen`:**
   - 6-step US town+service rank-and-rent site & partner tracker persisted to MongoDB `local_leadgen_sites` (`$1,000/mo = $10,000` in 10 months):
     - Ranks Top 5 US town+service niches (`searches > companies`) using card-free Overpass/Geoapify company counts + user Keyword Planner/Maps demand inputs.
     - Plans exact `city+service.com` domain candidates (`~$11/yr`), generates answer-first Q&A HTML pages (one page per question for Google/ChatGPT/Claude) with lead form + Twilio local forwarding number slot (`~$1/mo`), enforces explicit **lead-connector disclosure** and **`no_fake_gbp_listing`**, tracks Search Console submission, and tracks free trial calls → `$1,000/mo` partner offers.
