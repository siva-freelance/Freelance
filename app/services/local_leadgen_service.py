"""6-step US town service lead-gen ('rank and rent' $1,000/mo -> $10k) service backed by MongoDB."""

from concurrent.futures import ThreadPoolExecutor
import contextvars
from datetime import datetime, timezone
import html
import logging
import math
import re
from typing import Any
from urllib.parse import quote_plus

from app.config.settings import Settings
from app.models.dtos import LocalLeadGenCreateDTO, LocalLeadGenUpdateDTO
from app.models.repositories import LocalLeadGenRepository
from app.services.business_search_service import BusinessSearchService
from app.services.correlation import log_event

logger = logging.getLogger("freelance_mvc")


def _domain_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _question_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:60] or "question"


def _default_questions(city: str, state: str, service: str) -> list[str]:
    loc = f"{city}, {state}"
    svc = service.strip()
    return [
        f"How much does {svc} cost in {loc}?",
        f"Who offers same-day or emergency {svc} in {loc}?",
        f"Are {svc} providers in {loc} licensed and insured?",
        f"How long does a typical {svc} job take in {loc}?",
        f"What should homeowners check before hiring {svc} in {loc}?",
    ]


class LocalLeadGenService:
    """Implements the 6-step $10,000 local service lead-gen workflow safely and persistently."""

    def __init__(
        self,
        settings: Settings,
        repo: LocalLeadGenRepository,
        business_search: BusinessSearchService | None = None,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._biz_search = business_search

    def _estimate_competitors(
        self,
        city: str,
        state: str,
        service: str,
        override: int | None,
        *,
        lookup_live: bool,
    ) -> tuple[int, str]:
        if override is not None:
            return override, "manual_maps_verified"
        if lookup_live and self._biz_search is not None:
            found, provider, _warnings = self._biz_search.discover_businesses(
                city=f"{city}, {state}",
                business_type=service,
                region_hint="United States",
                limit=50,
            )
            if provider != "none":
                return len(found), f"live_{provider}"
        return 0, "needs_manual_maps_verification"

    @staticmethod
    def _build_qa_page(
        *,
        question: str,
        city: str,
        state: str,
        service: str,
        domain: str,
        phone_display: str,
        disclosure: str,
    ) -> dict[str, Any]:
        """Step 3 & 4: One page per question, first-line direct answer for Google/AI, form + phone + disclosure."""
        slug = _question_slug(question)
        url_path = f"/{slug}"
        q_low = question.lower()
        loc = f"{city}, {state}"

        if "cost" in q_low or "much" in q_low or "price" in q_low:
            first_line = (
                f"In {loc}, typical {service} service ranges from a standard diagnostic visit to full-scope work "
                "depending on urgency, parts, and access—request an upfront estimate before booking."
            )
        elif "same-day" in q_low or "emergency" in q_low or "fast" in q_low:
            first_line = (
                f"Same-day {service} appointments are often available in {loc} when local dispatch slots are open—calling "
                "directly or submitting your zip code connects you with an available technician faster."
            )
        elif "licensed" in q_low or "insured" in q_low:
            first_line = (
                f"Always confirm state/local licensing, proof of liability insurance, and written workmanship terms before hiring "
                f"any {service} contractor in {loc}."
            )
        elif "long" in q_low or "time" in q_low:
            first_line = (
                f"Most standard {service} jobs in {loc} finish within a few hours to one business day, while permit-heavy "
                "installations take longer."
            )
        else:
            first_line = (
                f"Before booking {service} in {loc}, compare written estimates, check licensing, and confirm turnaround time "
                "in writing."
            )

        tel_href = re.sub(r"[^+0-9]", "", phone_display) or "+10000000000"
        esc_q = html.escape(question)
        esc_ans = html.escape(first_line)
        esc_phone = html.escape(phone_display or "Configure TWILIO_PHONE_NUMBER (~$1/mo)")
        esc_disc = html.escape(disclosure)
        esc_loc = html.escape(loc)

        html_snippet = (
            f"<article data-page=\"{url_path}\" data-domain=\"{html.escape(domain)}\">\n"
            f"  <h1>{esc_q}</h1>\n"
            f"  <p class=\"first-line-answer\"><strong>Direct Answer:</strong> {esc_ans}</p>\n"
            f"  <section class=\"cta-box\">\n"
            f"    <p>Need help in {esc_loc}? Call: <a href=\"tel:{tel_href}\">{esc_phone}</a></p>\n"
            f"    <form method=\"post\" action=\"/submit-lead\">\n"
            f"      <input type=\"text\" name=\"name\" placeholder=\"Your name\" required />\n"
            f"      <input type=\"tel\" name=\"phone\" placeholder=\"Phone number\" required />\n"
            f"      <button type=\"submit\">Request Local Quote</button>\n"
            f"    </form>\n"
            f"  </section>\n"
            f"  <footer class=\"disclosure\">{esc_disc}</footer>\n"
            f"</article>"
        )
        return {
            "slug": url_path,
            "question": question,
            "first_line_answer": first_line,
            "has_form": True,
            "has_phone": True,
            "phone_displayed": phone_display,
            "has_connector_disclosure": True,
            "html_snippet": html_snippet,
        }

    def create_plan(self, payload: LocalLeadGenCreateDTO) -> dict[str, Any]:
        """Execute Steps 1->6, store cleanly in MongoDB `local_leadgen_sites`, and return domain doc."""
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def eval_candidate(cand):
            companies, source_label = self._estimate_competitors(
                cand.city,
                cand.state,
                cand.service,
                cand.competitor_companies_override,
                lookup_live=payload.lookup_live_competitors,
            )
            searches = cand.monthly_searches_estimate
            ratio = round(searches / max(companies, 1), 2) if (searches > 0 and source_label != "needs_manual_maps_verification") else 0.0
            domain = f"{_domain_slug(cand.city)}{_domain_slug(cand.service)}.com"
            q_kw = quote_plus(f"{cand.service} {cand.city} {cand.state}")
            return {
                "city": cand.city,
                "state": cand.state,
                "service": cand.service,
                "monthly_searches_estimate": searches,
                "estimated_local_companies": companies,
                "competitor_data_source": source_label,
                "searches_gt_companies": (
                    source_label != "needs_manual_maps_verification"
                    and searches > companies
                    and searches > 0
                ),
                "opportunity_ratio": ratio,
                "exact_domain": domain,
                "keyword_planner_verify_url": "https://ads.google.com/home/tools/keyword-planner/",
                "google_maps_verify_url": f"https://www.google.com/maps/search/{q_kw}",
            }

        with ThreadPoolExecutor(max_workers=4) as pool:
            scored_markets = list(
                pool.map(
                    lambda c: contextvars.copy_context().run(eval_candidate, c),
                    payload.candidates,
                )
            )

        scored_markets.sort(
            key=lambda m: (m["searches_gt_companies"], m["opportunity_ratio"], m["monthly_searches_estimate"]),
            reverse=True,
        )
        top_5 = scored_markets[:5]
        winner = top_5[0]
        rec_domain = winner["exact_domain"]
        site_key = f"leadgen_{_domain_slug(winner['city'])}_{_domain_slug(winner['state'])}_{_domain_slug(winner['service'])}"

        twilio_num = payload.twilio_phone_number or self._settings.twilio_phone_number
        fwd_num = payload.forward_to_phone or self._settings.leadgen_forward_to_phone
        questions = payload.questions or _default_questions(winner["city"], winner["state"], winner["service"])
        qa_pages = [
            self._build_qa_page(
                question=q,
                city=winner["city"],
                state=winner["state"],
                service=winner["service"],
                domain=rec_domain,
                phone_display=twilio_num,
                disclosure=payload.connector_disclosure,
            )
            for q in questions
        ]

        months_goal = max(1, math.ceil(10000 / payload.flat_monthly_fee_usd))
        pitch_template = (
            f"Hi [Owner Name],\n\n"
            f"I run an independent local {winner['service']} information site for {winner['city']}, {winner['state']} "
            f"({rec_domain}) that connects homeowners directly with vetted local providers. "
            f"We're getting local customer calls now — I'd like to send you the first few calls free so you can test call quality.\n\n"
            f"If they close jobs for you, we can lock all exclusive calls from the site for a flat ${payload.flat_monthly_fee_usd:,}/month "
            "(no per-lead auction fees). Can I route the next couple of inquiries to your shop this week?"
        )
        gsc_checklist = [
            f"1. Verify domain ownership for {rec_domain} in Google Search Console (DNS TXT record).",
            "2. Submit XML sitemap listing all one-question-per-page URLs.",
            "3. Inspect top Q&A URLs to confirm mobile rendering & Request Indexing.",
            "4. Never create a fake Google Business Profile / Maps pin; rely on organic search + AI answers.",
        ]

        doc = {
            "site_key": site_key,
            "service": winner["service"],
            "recommended_domain": rec_domain,
            "estimated_domain_cost_yearly_usd": 11.0,
            "estimated_twilio_monthly_usd": 1.0,
            "top_5_markets": top_5,
            "qa_pages": qa_pages,
            "twilio_phone_number": twilio_num,
            "forward_to_phone": fwd_num,
            "connector_disclosure": payload.connector_disclosure,
            "no_fake_gbp_listing": True,
            "google_search_console_checklist": gsc_checklist,
            "google_search_console_submitted": False,
            "domain_purchased": False,
            "free_trial_calls_given": 0,
            "flat_monthly_fee_usd": payload.flat_monthly_fee_usd,
            "months_to_10k_goal": months_goal,
            "projected_10_month_revenue_usd": payload.flat_monthly_fee_usd * 10,
            "partner_pitch_template": pitch_template,
            "partner_company_name": "",
            "partner_company_email": "",
            "status": "researching",
            "notes": "",
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        saved = self._repo.upsert_one(doc)
        log_event(logger, "local_leadgen_created", site_key=site_key, domain=rec_domain, pages=len(qa_pages))
        return saved

    def list_plans(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo.list_all(status=status, limit=limit)

    def update_plan(self, site_key: str, payload: LocalLeadGenUpdateDTO) -> dict[str, Any]:
        fields: dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        for k in (
            "status",
            "domain_purchased",
            "google_search_console_submitted",
            "free_trial_calls_given",
            "partner_company_name",
            "partner_company_email",
            "notes",
        ):
            val = getattr(payload, k)
            if val is not None:
                fields[k] = val
        updated = self._repo.update_fields(site_key, fields)
        if updated is None:
            raise LookupError(f"Local lead-gen plan '{site_key}' was not found.")
        return updated
