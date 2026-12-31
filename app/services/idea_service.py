"""5-step startup idea research workflow (Problem -> TrustMRR -> Flippa -> IdeaBrowser -> Validate/Build)."""

from datetime import datetime, timezone
import hashlib
import http.client
import json
import logging
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from app.config.settings import Settings
from app.models.dtos import IdeaCreateDTO, IdeaStatusUpdateDTO
from app.models.repositories import IdeaRepository
from app.services.correlation import log_event
from app.services.http_client import HostCooldownTracker, safe_http_request

logger = logging.getLogger("freelance_mvc")

FLIPPA_SAAS_MULTIPLE_PROFIT = (2.4, 4.5)
FLIPPA_SAAS_MULTIPLE_ARR = (2.0, 3.5)


class IdeaService:
    """Implements the 5-step problem-first workflow backed by MongoDB `ideas` (zero CSV)."""

    AUTO_IDEAS = [
        ("Dental clinics lose after-hours patient calls and missed bookings.", "AI Automation", ["FastAPI", "Next.js", "AI Automation"], 2500),
        ("Small contractors lose leads because estimates are slow and inconsistent.", "SaaS", ["Python", "React", "Automation"], 2000),
        ("Local clinics waste staff time answering the same FAQs before appointments.", "AI Automation", ["FastAPI", "OpenAI", "Web Engineering"], 2500),
        ("Independent agencies need one repeatable pipeline for qualified client leads.", "Agency Productized", ["Lead Research", "Gmail", "Automation"], 3000),
        ("Small ecommerce stores cannot quickly turn low-margin products into useful bundles.", "Micro-Tool", ["Shopify", "Python", "Analytics"], 2000),
    ]

    def __init__(
        self,
        settings: Settings,
        repo: IdeaRepository,
        http_json_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._http_json_fn = http_json_fn
        self._cooldowns = HostCooldownTracker(cooldown_seconds=120)

    def _get_json(self, url: str, timeout_seconds: int, headers: dict[str, str] | None = None) -> Any:
        if self._http_json_fn is not None:
            return self._http_json_fn(url, timeout_seconds, self._settings.external_user_agent, headers=headers)
        raw = safe_http_request(
            url,
            timeout_seconds=timeout_seconds,
            max_attempts=2,
            user_agent=self._settings.external_user_agent,
            headers=headers,
            cooldown=self._cooldowns,
        )
        return json.loads(raw)

    @staticmethod
    def _build_idea_key(problem: str, category: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "_", problem.lower()).strip("_")[:28] or "idea"
        digest = hashlib.sha1(f"{category.lower()}::{problem.lower()}".encode("utf-8")).hexdigest()[:8]
        return f"idea_{slug}_{digest}"

    def _query_trustmrr(self, category: str, target_mrr_usd: int, fetch_live: bool) -> dict[str, Any]:
        """Step 2: Query TrustMRR REST API (if key configured) or public AI discovery metadata."""
        comps: list[dict[str, Any]] = []
        public_discovery: dict[str, Any] = {}
        mode = "research_links_only"
        note = "Inspect TrustMRR verified MRR models or add TRUSTMRR_API_KEY in .env for authenticated comps."

        if fetch_live and self._settings.trustmrr_api_key:
            qs = urlencode({"onSale": "true", "limit": 10})
            url = f"{self._settings.trustmrr_base_url}?{qs}"
            try:
                raw = self._get_json(
                    url,
                    min(12, self._settings.network_timeout_seconds),
                    headers={"Authorization": f"Bearer {self._settings.trustmrr_api_key}"},
                )
                rows = raw.get("data") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                for row in rows[:5]:
                    if not isinstance(row, dict):
                        continue
                    comps.append({
                        "name": str(row.get("name") or row.get("slug") or "Verified Startup"),
                        "mrr_usd": row.get("mrr") or row.get("monthlyRevenue"),
                        "asking_price": row.get("askingPrice"),
                        "multiple": row.get("multiple"),
                        "url": f"https://trustmrr.com/startup/{row.get('slug', '')}" if row.get("slug") else "https://trustmrr.com",
                    })
                mode = "live_api"
                note = f"Fetched {len(comps)} verified TrustMRR startup record(s)."
            except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
                mode = "api_error_fallback"
                note = f"TrustMRR API lookup failed ({type(exc).__name__}); use verified research links below."
        elif fetch_live:
            try:
                raw = self._get_json(
                    self._settings.trustmrr_discovery_url,
                    min(8, self._settings.network_timeout_seconds),
                )
                if isinstance(raw, dict) and raw:
                    public_discovery = {k: v for k, v in list(raw.items())[:8]}
                    mode = "public_discovery"
                    note = "Retrieved public TrustMRR AI discovery metadata (set TRUSTMRR_API_KEY for full revenue comps)."
            except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError):
                pass

        return {
            "source": "TrustMRR (https://trustmrr.com)",
            "mode": mode,
            "target_mrr_usd": target_mrr_usd,
            "verified_startups": comps,
            "public_discovery": public_discovery,
            "explore_url": f"https://trustmrr.com/?{urlencode({'category': category})}",
            "api_docs_url": "https://trustmrr.com/api",
            "note": note,
        }

    @staticmethod
    def _build_flippa_benchmarks(problem: str, category: str, target_mrr_usd: int) -> dict[str, Any]:
        """Step 3: Comparable SaaS/online business exit multiples and Flippa search links."""
        target_arr = target_mrr_usd * 12
        exit_arr_low = int(round(target_arr * FLIPPA_SAAS_MULTIPLE_ARR[0]))
        exit_arr_high = int(round(target_arr * FLIPPA_SAAS_MULTIPLE_ARR[1]))
        est_annual_profit = int(round(target_arr * 0.8))
        exit_profit_low = int(round(est_annual_profit * FLIPPA_SAAS_MULTIPLE_PROFIT[0]))
        exit_profit_high = int(round(est_annual_profit * FLIPPA_SAAS_MULTIPLE_PROFIT[1]))
        keywords = " ".join(re.findall(r"[A-Za-z0-9]+", problem)[:5]) or category
        return {
            "source": "Flippa (https://flippa.com)",
            "search_url": f"https://flippa.com/search?{urlencode({'query': keywords})}",
            "saas_benchmarks": {
                "annual_net_profit_multiple": f"{FLIPPA_SAAS_MULTIPLE_PROFIT[0]}x–{FLIPPA_SAAS_MULTIPLE_PROFIT[1]}x",
                "arr_multiple": f"{FLIPPA_SAAS_MULTIPLE_ARR[0]}x–{FLIPPA_SAAS_MULTIPLE_ARR[1]}x",
            },
            "projection_at_target_mrr": {
                "target_arr_usd": target_arr,
                "estimated_sale_range_by_arr_usd": [exit_arr_low, exit_arr_high],
                "estimated_sale_range_by_profit_usd": [exit_profit_low, exit_profit_high],
            },
            "note": "Check active listings under SaaS/Shopify/content sites to confirm real buyer demand and churn sensitivity.",
        }

    @staticmethod
    def _build_ideabrowser_signals(problem: str, skills: list[str], budget_usd: int) -> dict[str, Any]:
        """Step 4: Trending opportunities & buyer fit checklist modeled on IdeaBrowser."""
        return {
            "source": "IdeaBrowser (https://www.ideabrowser.com)",
            "database_url": "https://www.ideabrowser.com/database",
            "trends_url": "https://www.ideabrowser.com/trends",
            "fit_inputs": {
                "problem_anchor": problem,
                "skills": skills or ["Web engineering", "AI automation"],
                "build_budget_usd": budget_usd,
            },
            "trend_checks": [
                "Search growth in Google Trends / IdeaBrowser for this workflow over the last 12 months",
                "Confirm buyers already spend money on manual labor, spreadsheets, or agency retainers for this problem",
                "Verify distribution channel (outbound cold email, SEO Q&A, marketplaces, or Shopify/App store)",
            ],
        }

    def create_or_evaluate(self, payload: IdeaCreateDTO) -> dict[str, Any]:
        """Run steps 1->5 for a startup problem, save in MongoDB `ideas`, and return domain doc."""
        payload_values = payload.model_dump()
        if not payload_values["problem"].strip():
            existing = self._repo.list_all(limit=200)
            existing_problems = {str(row.get("problem", "")).strip() for row in existing}
            choice = next(
                (candidate for candidate in self.AUTO_IDEAS if candidate[0] not in existing_problems),
                self.AUTO_IDEAS[(len(existing) + datetime.now(timezone.utc).day) % len(self.AUTO_IDEAS)],
            )
            payload_values["problem"] = choice[0]
            payload_values["category"] = choice[1]
            payload_values["skills"] = choice[2]
            payload_values["target_mrr_usd"] = choice[3]
            payload = IdeaCreateDTO(**payload_values)
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        idea_key = self._build_idea_key(payload.problem, payload.category)

        step_1 = {
            "rule": "Start with a recurring problem you cannot stop thinking about, not a random idea.",
            "problem": payload.problem,
            "target_audience": payload.target_audience or "SMBs or operators feeling this bottleneck weekly",
            "skills": payload.skills,
        }
        step_2 = self._query_trustmrr(payload.category, payload.target_mrr_usd, payload.fetch_live_trustmrr)
        step_3 = self._build_flippa_benchmarks(payload.problem, payload.category, payload.target_mrr_usd)
        step_4 = self._build_ideabrowser_signals(payload.problem, payload.skills, payload.budget_usd)
        step_5 = {
            "checklist": [
                "Pick ONE sharpest wedge solving the problem in < 48 hours of setup for buyers",
                "Talk to 5 people experiencing this problem before writing production SaaS code",
                "Ask for a small paid pilot ($100–$500 setup or LOI) to validate willingness to pay",
                "Ship lean v1 inside build budget and verify Stripe MRR vs TrustMRR comps",
            ],
            "next_action": "Review TrustMRR/Flippa comps, set chosen_angle via PATCH /api/getIdea/{idea_key}, and validate with 5 buyers.",
        }

        doc = {
            "idea_key": idea_key,
            "problem": payload.problem,
            "category": payload.category,
            "target_audience": payload.target_audience,
            "skills": payload.skills,
            "budget_usd": payload.budget_usd,
            "target_mrr_usd": payload.target_mrr_usd,
            "step_1_problem_brief": step_1,
            "step_2_trustmrr": step_2,
            "step_3_flippa": step_3,
            "step_4_ideabrowser": step_4,
            "step_5_validation": step_5,
            "status": "exploring",
            "chosen_angle": "",
            "validation_notes": payload.notes,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        saved = self._repo.upsert_one(doc)
        log_event(logger, "idea_evaluated", idea_key=idea_key, trustmrr_mode=step_2["mode"])
        return saved

    def list_ideas(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo.list_all(status=status, limit=limit)

    def update_idea(self, idea_key: str, payload: IdeaStatusUpdateDTO) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "status": payload.status,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if payload.chosen_angle is not None:
            fields["chosen_angle"] = payload.chosen_angle
        if payload.validation_notes is not None:
            fields["validation_notes"] = payload.validation_notes
        updated = self._repo.update_fields(idea_key, fields)
        if updated is None:
            raise LookupError(f"Idea '{idea_key}' was not found.")
        return updated
