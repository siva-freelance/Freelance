"""Multi-source freelance job scanning (PeoplePerHour + Twine), manual DTO import, and proposal drafting."""

from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import http.client
from json import JSONDecoder
import random
import re
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

from pydantic import ValidationError

from app.config.settings import Settings
from app.models.dtos import (
    JobScanRequestDTO,
    JobScanResponseDTO,
    ManualProjectsImportRequestDTO,
    ManualProjectsImportResponseDTO,
    ProjectListingDTO,
    SourceCatalogItemDTO,
    SourceStatusDTO,
    is_safe_http_url,
    normalize_country_value,
)
from app.models.repositories import PphRepository

STATE_MARKER = "window.PPHReact.initialState="
COUNTRIES = {"uk": "United Kingdom", "us": "United States"}
ALLOWED_PROJECT_TYPES = {"fixed_price", "hourly", "contract", "freelance", "project"}
CLOSED_STATUSES = {"closed", "expired", "filled", "inactive"}
FULL_TIME_TERMS = re.compile(
    r"\b(?:full[\s-]?time|permanent|salary|salaried|employee|employment|"
    r"w-?2|visa sponsorship|internship)\b",
    re.IGNORECASE,
)
SKIP_TERMS = re.compile(
    r"\b(?:hacked|malware|compromised|beta test|uk-based|uk only|resident in the uk|"
    r"cant log in|can't log in|reset password)\b",
    re.IGNORECASE,
)
FX_TO_USD = {"USD": 1.0, "$": 1.0, "GBP": 1.27, "£": 1.27, "EUR": 1.08, "€": 1.08}
TECH_SIGNALS = [
    ("next.js", "Next.js"),
    ("react", "React"),
    ("typescript", "TypeScript"),
    ("tailwind", "Tailwind CSS"),
    ("supabase", "Supabase"),
    ("postgresql", "PostgreSQL"),
    ("node.js", "Node.js"),
    ("python", "Python"),
    ("fastapi", "FastAPI"),
    ("rest api", "REST APIs"),
    ("wordpress", "WordPress"),
    ("woocommerce", "WooCommerce"),
    ("hostinger", "Hostinger"),
    ("seo", "SEO"),
    ("ai search", "AI search optimization"),
    ("admin dashboard", "admin dashboards"),
    ("e-commerce", "e-commerce flows"),
    ("booking", "booking systems"),
]


class ListingCardParser(HTMLParser):
    """HTML parser extracting job cards from Twine listing pages."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__()
        self.cards: list[dict[str, Any]] = []
        self.card: dict[str, Any] | None = None
        self.depth = 0
        self.anchor_text: list[str] | None = None

    def handle_starttag(self, tag: str, raw_attributes: list[tuple[str, str | None]]) -> None:
        attributes = dict(raw_attributes)
        if self.card is None:
            if tag == "article" and attributes.get("data-job-id"):
                self.card = {
                    "id": attributes["data-job-id"],
                    "text": [],
                    "links": [],
                    "title": "",
                }
                self.depth = 1
            return

        if tag not in self.VOID_TAGS:
            self.depth += 1
        href = attributes.get("href") or ""
        if tag == "a" and href:
            self.card["links"].append(href)
            self.anchor_text = []

    def handle_data(self, data: str) -> None:
        if self.card is None:
            return
        text = data.strip()
        if text:
            self.card["text"].append(text)
            if self.anchor_text is not None:
                self.anchor_text.append(text)

    def handle_endtag(self, tag: str) -> None:
        if self.card is None:
            return
        if tag == "a" and self.anchor_text is not None:
            anchor_text = " ".join(self.anchor_text).strip()
            if (
                anchor_text.lower()
                not in {
                    "external", "read more", "view job", "view on site",
                    "apply", "apply now", "easy apply",
                }
                and not self.card["title"]
            ):
                self.card["title"] = anchor_text
            self.anchor_text = None
        if tag not in self.VOID_TAGS:
            self.depth -= 1
            if self.depth == 0:
                self.cards.append(self.card)
                self.card = None


def parse_posted_at(value: str | None) -> datetime | None:
    """Parse ISO-8601 date/datetime strings into UTC-aware datetimes."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        posted_at = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    return posted_at


def country_in_listing(text: str) -> str:
    if re.search(r"\b(?:United Kingdom|Great Britain|UK|U\.K\.)\b", text, re.IGNORECASE):
        return COUNTRIES["uk"]
    if re.search(
        r"\b(?:United States(?: of America)?|USA|U\.S\.A\.|US[- ]based|U\.S\.-based)\b",
        text,
        re.IGNORECASE,
    ):
        return COUNTRIES["us"]
    return ""


def relative_posted_at(text: str) -> str | None:
    match = re.search(
        r"\bPosted\s+(today|yesterday|\d+\s+(?:hours?|days?|weeks?|months?)\s+ago)\b",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    age = match.group(1).lower()
    if age == "today":
        delta = timedelta()
    elif age == "yesterday":
        delta = timedelta(days=1)
    else:
        amount_str, unit = age.split()[:2]
        amount = int(amount_str)
        if unit.startswith("hour"):
            delta = timedelta(hours=amount)
        elif unit.startswith("day"):
            delta = timedelta(days=amount)
        elif unit.startswith("week"):
            delta = timedelta(weeks=amount)
        else:
            delta = timedelta(days=30 * amount)
    return (datetime.now(timezone.utc) - delta).replace(microsecond=0).isoformat()


def check_listing_eligibility(
    listing: ProjectListingDTO,
    countries: set[str],
    cutoff: datetime,
) -> tuple[bool, str]:
    """Validate listing DTO against target countries, contract types, open status, and recency."""
    if listing.status in CLOSED_STATUSES:
        return False, f"status '{listing.status}' is closed"
    if normalize_country_value(listing.country) not in countries:
        return False, f"country '{listing.country}' outside target filter"
    if listing.project_type not in ALLOWED_PROJECT_TYPES:
        return False, f"project_type '{listing.project_type}' not freelance/contract"
    if FULL_TIME_TERMS.search(f"{listing.title} {listing.description}"):
        return False, "contains full-time/W-2 employment signal"
    posted = parse_posted_at(listing.posted_at)
    if posted is None or posted < cutoff:
        return False, "posted_at missing, invalid, or older than cutoff window"
    return True, ""


class PphService:
    """Scans PeoplePerHour & Twine, handles manual DTO imports, scores projects, and persists to MongoDB."""

    def __init__(
        self,
        settings: Settings,
        repo: PphRepository,
        fetcher: Callable[[str, int, int], str] | None = None,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._fetcher = fetcher or self._default_fetch_url

    def get_source_catalog(self) -> list[SourceCatalogItemDTO]:
        """Return all 16 automatic and manual discovery platforms matching baseline catalog."""
        return [
            SourceCatalogItemDTO(name="PeoplePerHour", url=self._settings.pph_source_url, mode="automatic"),
            SourceCatalogItemDTO(name="Twine", url=self._settings.twine_source_url, mode="automatic"),
            SourceCatalogItemDTO(name="Fiverr", url="https://www.fiverr.com/categories/programming-tech", mode="manual_dto", note="Client briefs require seller account; import via POST /api/jobs/import"),
            SourceCatalogItemDTO(name="Upwork", url="https://www.upwork.com/nx/search/jobs/", mode="manual_dto", note="Public page may require account filters; import via POST /api/jobs/import"),
            SourceCatalogItemDTO(name="Contra", url="https://contra.com/opportunities", mode="manual_dto", note="Account required"),
            SourceCatalogItemDTO(name="Hubstaff Talent", url="https://hubstafftalent.net", mode="manual_review", note="Browse-jobs link needs checking"),
            SourceCatalogItemDTO(name="Guru", url="https://www.guru.com/d/jobs/", mode="manual_dto", note="Listing access may be restricted; import via POST /api/jobs/import"),
            SourceCatalogItemDTO(name="Freelancer.com", url="https://www.freelancer.com/jobs/", mode="manual_dto", note="Country/date not reliable in listing"),
            SourceCatalogItemDTO(name="Indie Hackers", url="https://www.indiehackers.com/", mode="manual_discovery", note="Founder discovery; not a job board"),
            SourceCatalogItemDTO(name="Reddit r/forhire", url="https://www.reddit.com/r/forhire/", mode="manual_discovery", note="Review [Hiring] threads directly"),
            SourceCatalogItemDTO(name="Workana", url="https://www.workana.com/jobs?category=it-programming", mode="manual_dto", note="Account required"),
            SourceCatalogItemDTO(name="We Work Remotely", url="https://weworkremotely.com/categories/remote-full-stack-programming-jobs", mode="manual_review", note="Mixed employment and contract posts"),
            SourceCatalogItemDTO(name="Product Hunt", url="https://www.producthunt.com/", mode="manual_discovery", note="Founder discovery"),
            SourceCatalogItemDTO(name="Y Combinator companies", url="https://www.ycombinator.com/companies", mode="manual_discovery", note="Founder discovery"),
            SourceCatalogItemDTO(name="LinkedIn Services", url="https://www.linkedin.com/services/", mode="manual_discovery", note="Client discovery/account"),
            SourceCatalogItemDTO(name="Crunchbase", url="https://www.crunchbase.com/discover/organization.companies", mode="manual_discovery", note="Company discovery; access may be restricted"),
        ]

    @staticmethod
    def _default_fetch_url(url: str, timeout_seconds: int, max_attempts: int) -> str:
        request = Request(
            url,
            headers={
                "Accept": "text/html",
                "User-Agent": "FreelanceOutreachMVC/0.1 (personal project research)",
            },
        )
        for attempt in range(max_attempts):
            try:
                with urlopen(request, timeout=timeout_seconds) as response:
                    return response.read().decode("utf-8", errors="replace")
            except HTTPError as error:
                retryable = error.code == 429 or 500 <= error.code < 600
                if not retryable or attempt == max_attempts - 1:
                    raise
            except (URLError, http.client.HTTPException, TimeoutError, OSError):
                if attempt == max_attempts - 1:
                    raise
            delay = (2**attempt) + random.uniform(0.1, 0.5)
            time.sleep(delay)
        raise RuntimeError(f"Source {url} could not be reached after retries.")

    @staticmethod
    def parse_pph_projects(page_html: str) -> list[dict[str, Any]]:
        marker_pos = page_html.find(STATE_MARKER)
        if marker_pos < 0:
            raise ValueError("PeoplePerHour page no longer contains embedded project state.")
        state, _ = JSONDecoder().raw_decode(page_html[marker_pos + len(STATE_MARKER) :])
        projects = state.get("entities", {}).get("projects")
        if not isinstance(projects, dict):
            raise ValueError("Unexpected PeoplePerHour payload format.")
        return [
            rec["attributes"]
            for rec in projects.values()
            if isinstance(rec, dict) and isinstance(rec.get("attributes"), dict)
        ]

    @classmethod
    def extract_pph_listings(
        cls,
        page_html: str,
        countries: set[str],
        cutoff: datetime,
    ) -> list[ProjectListingDTO]:
        listings: list[ProjectListingDTO] = []
        for proj in cls.parse_pph_projects(page_html):
            client = proj.get("client")
            if not isinstance(client, dict) or proj.get("item_type") != "job":
                continue
            url = proj.get("url")
            if proj.get("open") is not True or not is_safe_http_url(url):
                continue
            desc = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", proj.get("proj_desc") or "")).strip()
            budget = proj.get("budget")
            currency = proj.get("currency")
            try:
                dto = ProjectListingDTO(
                    source="PeoplePerHour",
                    country=client.get("country") or "",
                    city=client.get("city") or "",
                    title=proj.get("title") or "",
                    project_type=proj.get("project_type") or "",
                    budget=f"{currency} {budget}" if budget is not None else "",
                    posted_at=proj.get("posted_dt") or "",
                    proposal_count=proj.get("proposalCount"),
                    project_url=url,
                    description=desc,
                    status="open",
                )
            except ValidationError:
                # Skip individual malformed PPH records without aborting the scan
                continue
            ok, _ = check_listing_eligibility(dto, countries, cutoff)
            if ok:
                listings.append(dto)
        return listings

    def parse_twine_listings(
        self,
        page_html: str,
        countries: set[str],
        cutoff: datetime,
    ) -> list[ProjectListingDTO]:
        parser = ListingCardParser()
        parser.feed(page_html)
        if not parser.cards:
            raise ValueError("Twine page no longer contains recognizable job cards.")

        listings: list[ProjectListingDTO] = []
        for card in parser.cards:
            text = " ".join(card["text"])
            if not card["title"] or not card["links"]:
                continue
            url = urljoin(self._settings.twine_source_url, card["links"][0])
            if not is_safe_http_url(url):
                continue
            country = country_in_listing(f"{text} {url}")
            posted_at = relative_posted_at(text)
            if not country or not posted_at:
                continue
            if not re.search(r"\b(?:contract|freelance|day rate|fixed[- ]price|hourly)\b", text, re.IGNORECASE):
                continue

            budget_match = re.search(r"[$£€]\s?[\d,]+(?:\s*[–-]\s*[$£€]?\s?[\d,]+)?", text)
            try:
                dto = ProjectListingDTO(
                    source="Twine",
                    country=country,
                    city="",
                    title=card["title"],
                    project_type="contract",
                    budget=budget_match.group(0) if budget_match else "",
                    posted_at=posted_at,
                    proposal_count="",
                    project_url=url,
                    description=text[:4000],
                    status="open",
                )
            except ValidationError:
                continue
            ok, _ = check_listing_eligibility(dto, countries, cutoff)
            if ok:
                listings.append(dto)
        return listings

    @staticmethod
    def _parse_budget_usd(budget_text: str) -> float:
        text = (budget_text or "").replace(",", "").strip()
        m = re.match(r"([A-Z]{3}|[$£€])\s*([0-9]+(?:\.[0-9]+)?)", text)
        if not m:
            return 0.0
        return float(m.group(2)) * FX_TO_USD.get(m.group(1), 1.0)

    @staticmethod
    def _extract_stack(text: str) -> list[str]:
        low = text.lower()
        found: list[str] = []
        for needle, label in TECH_SIGNALS:
            if needle in low and label not in found:
                found.append(label)
        return found[:5]

    @classmethod
    def score_and_draft(cls, listing: ProjectListingDTO, signature: str) -> dict[str, Any]:
        text = f"{listing.title} {listing.description}"
        budget_usd = cls._parse_budget_usd(listing.budget)
        try:
            proposals = int(listing.proposal_count or 0)
        except ValueError:
            proposals = 0

        if SKIP_TERMS.search(text):
            tier, score, reason = "skip", 0, "Security/location-gated or low-fit brief"
        elif budget_usd > 0 and budget_usd < 150:
            tier, score, reason = "skip", 10, f"Low budget ({listing.budget})"
        elif "pharmacy" in text.lower() and "ios" in text.lower() and budget_usd < 1000:
            tier, score, reason = "skip", 15, f"Scope exceeds budget ({listing.budget})"
        else:
            score = 40
            if budget_usd >= 1000:
                score += 30
            elif budget_usd >= 500:
                score += 20
            elif budget_usd > 0:
                score += 10
            else:
                score += 12
            stack = cls._extract_stack(text)
            score += min(len(stack) * 6, 24)
            if listing.proposal_count and proposals < 60:
                score += 10
            elif proposals > 100:
                score -= 5
            tier = "high" if score >= 75 else "medium"
            budget_label = f"~${budget_usd:.0f}" if budget_usd > 0 else "Undisclosed"
            prop_label = f"{proposals} proposals" if listing.proposal_count else "Proposal count N/A"
            reason = f"[{listing.source}] Budget {budget_label} | {prop_label} | Stack: {', '.join(stack) or 'general web'}"

        body = "" if tier == "skip" else cls._build_proposal(listing, signature)
        return {
            "source": listing.source,
            "project_url": listing.project_url,
            "title": listing.title,
            "country": listing.country,
            "city": listing.city,
            "project_type": listing.project_type,
            "budget": listing.budget,
            "proposal_count": listing.proposal_count,
            "posted_at": listing.posted_at,
            "tier": tier,
            "score": score,
            "reason": reason,
            "proposal_body": body,
            "status": "skipped" if tier == "skip" else "draft",
        }

    @classmethod
    def _build_proposal(cls, listing: ProjectListingDTO, signature: str) -> str:
        budget = listing.budget or "your budget"
        stack = cls._extract_stack(f"{listing.title} {listing.description}")
        stack_line = ", ".join(stack) if stack else "clean, responsive web engineering"
        low = f"{listing.title} {listing.description}".lower()

        if "wordpress" in low and ("migration" in low or "hostinger" in low):
            approach = (
                "I'll start by auditing every existing page, URL slug, meta tag, and redirect before touching production, "
                "rebuild cleanly on WordPress inside Hostinger, and add schema/SEO markup to preserve rankings."
            )
            question = "Could you share the current URL so I can check page count and redirects first?"
        elif "e-commerce" in low and "next.js" in low:
            approach = (
                "I can build this cleanly with Next.js, TypeScript, Tailwind CSS, PostgreSQL, and Supabase—covering "
                "search, cart/checkout, role-based auth, and the admin sales dashboard with tested end-to-end flows."
            )
            question = "Which payment provider (e.g., Stripe) and shipping regions should we wire up first?"
        else:
            approach = (
                f"My focus is practical, maintainable delivery using {stack_line}—breaking scope into clear milestones "
                "with working previews so you can verify progress early."
            )
            question = "Could you share your target launch date and top 2 deliverables for Milestone 1?"

        return (
            f"Hi,\n\nI read through your brief for \"{listing.title}\". {approach}\n\n"
            f"Estimated approach: fixed milestones aligned with {budget}, clean source handover, "
            f"and direct communication throughout.\n\n{question}\n\nBest,\n{signature}"
        )

    def _persist_listings(self, listings: list[ProjectListingDTO], signature: str) -> tuple[int, int, int]:
        deduped = {item.project_url: item for item in listings if item.project_url}
        unique_listings = list(deduped.values())
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        proposals = [self.score_and_draft(item, signature) for item in unique_listings]
        self._repo.upsert_projects([item.model_dump() for item in unique_listings], now_iso)
        self._repo.upsert_proposals(proposals, now_iso)
        return (
            sum(1 for p in proposals if p["tier"] == "high"),
            sum(1 for p in proposals if p["tier"] == "medium"),
            sum(1 for p in proposals if p["tier"] == "skip"),
        )

    def scan_and_store(
        self,
        request: JobScanRequestDTO | None = None,
        *,
        country: str | None = None,
        days: int | None = None,
        signature: str | None = None,
        source: str | None = None,
    ) -> JobScanResponseDTO:
        """Scan PeoplePerHour and/or Twine, isolate source failures, and persist directly to MongoDB."""
        req = request or JobScanRequestDTO(
            source=source or "all",
            country=country or "both",
            days=days or self._settings.pph_default_days,
            signature=signature,
        )
        selected = set(COUNTRIES.values()) if req.country == "both" else {COUNTRIES[req.country]}
        cutoff = datetime.now(timezone.utc) - timedelta(days=req.days)
        sig = (req.signature or self._settings.default_signature).strip()

        targets = [
            ("peopleperhour", "PeoplePerHour", self._settings.pph_source_url),
            ("twine", "Twine", self._settings.twine_source_url),
        ]
        if req.source != "all":
            targets = [t for t in targets if t[0] == req.source]

        collected: list[ProjectListingDTO] = []
        source_statuses: list[SourceStatusDTO] = []
        successful_sources = 0

        for sid, sname, url in targets:
            try:
                html = self._fetcher(
                    url,
                    self._settings.pph_http_timeout_seconds,
                    self._settings.pph_max_attempts,
                )
                found = (
                    self.extract_pph_listings(html, selected, cutoff)
                    if sid == "peopleperhour"
                    else self.parse_twine_listings(html, selected, cutoff)
                )
                successful_sources += 1
                collected.extend(found)
                source_statuses.append(SourceStatusDTO(source=sname, status="ok", eligible_count=len(found)))
            except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
                source_statuses.append(SourceStatusDTO(source=sname, status="error", error=str(exc)))

        if successful_sources == 0:
            raise RuntimeError("No sources could be scanned successfully.")

        deduped = list({item.project_url: item for item in collected if item.project_url}.values())
        high, medium, skipped = self._persist_listings(deduped, sig)

        return JobScanResponseDTO(
            scanned_eligible=len(deduped),
            uk_count=sum(1 for item in deduped if item.country == COUNTRIES["uk"]),
            us_count=sum(1 for item in deduped if item.country == COUNTRIES["us"]),
            proposals_high=high,
            proposals_medium=medium,
            proposals_skipped=skipped,
            sources=source_statuses,
        )

    def import_manual_projects(self, request: ManualProjectsImportRequestDTO) -> ManualProjectsImportResponseDTO:
        """Validate, normalize, filter, and persist manually collected listings directly to MongoDB (no CSV)."""
        selected = set(COUNTRIES.values()) if request.country == "both" else {COUNTRIES[request.country]}
        cutoff = datetime.now(timezone.utc) - timedelta(days=request.days)
        sig = (request.signature or self._settings.default_signature).strip()

        eligible: list[ProjectListingDTO] = []
        rejected: list[dict[str, str]] = []
        for item in request.items:
            dto = item.to_listing_dto(request.default_source)
            ok, reason = check_listing_eligibility(dto, selected, cutoff)
            if ok:
                eligible.append(dto)
            else:
                rejected.append({"project_url": dto.project_url, "reason": reason})

        deduped = list({x.project_url: x for x in eligible}.values())
        high, medium, skipped = self._persist_listings(deduped, sig)
        return ManualProjectsImportResponseDTO(
            submitted=len(request.items),
            eligible_saved=len(deduped),
            rejected_count=len(rejected),
            proposals_high=high,
            proposals_medium=medium,
            proposals_skipped=skipped,
            rejected_reasons=rejected,
        )

    def list_proposals(
        self,
        tier: str | None = None,
        source: str | None = None,
        country: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        norm_country = normalize_country_value(country) if country else None
        return self._repo.list_proposals(tier=tier, source=source, country=norm_country, limit=limit)
