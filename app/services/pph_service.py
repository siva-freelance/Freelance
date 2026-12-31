"""Unified multi-source discovery across all 16 SOURCE_CATALOG sites, manual DTOs, and proposals."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import contextvars
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import http.client
import json
from json import JSONDecoder
import logging
import re
from typing import Any, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

from pydantic import ValidationError

from app.config.settings import Settings
from app.models.dtos import (
    JobProposalUpdateDTO,
    ManualProjectsImportRequestDTO,
    ManualProjectsImportResponseDTO,
    ProjectListingDTO,
    SourceCatalogItemDTO,
    SourceCatalogStatusDTO,
    is_safe_http_url,
    normalize_country_value,
)
from app.models.repositories import LeadRepository, PphRepository
from app.services.correlation import log_event
from app.services.http_client import HostCooldownTracker, safe_http_request

logger = logging.getLogger("freelance_mvc")

STATE_MARKER = "window.PPHReact.initialState="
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
FX_TO_USD = {
    "USD": 1.0,
    "$": 1.0,
    "GBP": 1.27,
    "£": 1.27,
    "EUR": 1.08,
    "€": 1.08,
    "CAD": 0.72,
    "AUD": 0.65,
    "INR": 0.012,
}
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
    """Parse ISO-8601 or RFC-2822 dates into UTC-aware datetimes."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        posted_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            posted_at = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if posted_at is None:
            return None
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    return posted_at.astimezone(timezone.utc)


def country_in_listing(text: str) -> str:
    if re.search(r"\b(?:United Kingdom|Great Britain|UK|U\.K\.|London)\b", text, re.IGNORECASE):
        return "United Kingdom"
    if re.search(
        r"\b(?:United States(?: of America)?|USA|U\.S\.A\.|US[- ]based|U\.S\.-based|US Only|North America|Anywhere)\b",
        text,
        re.IGNORECASE,
    ):
        return "United States"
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


def build_source_catalog(settings: Settings) -> list[SourceCatalogItemDTO]:
    """Return all 16 discovery platforms matching baseline SOURCE_CATALOG without touching DB."""
    return [
        SourceCatalogItemDTO(name="PeoplePerHour", url=settings.pph_source_url, mode="automatic", note="Live embedded state scanner"),
        SourceCatalogItemDTO(name="Twine", url=settings.twine_source_url, mode="automatic", note="Live job card scanner"),
        SourceCatalogItemDTO(name="We Work Remotely", url=settings.wwr_source_url, mode="automatic", note="Public programming + full-stack RSS feeds filtered for contract/freelance"),
        SourceCatalogItemDTO(name="Y Combinator companies", url="https://www.ycombinator.com/companies", mode="automatic_feed", note="Public yc-oss company JSON discovery feed"),
        SourceCatalogItemDTO(name="Reddit r/forhire", url="https://www.reddit.com/r/forhire/", mode="oauth_optional", note="Public RSS/JSON retired; uses REDDIT_OAUTH_TOKEN or manual review"),
        SourceCatalogItemDTO(name="Freelancer.com", url="https://www.freelancer.com/jobs/", mode="oauth_optional", note="Uses FREELANCER_OAUTH_TOKEN or import via POST /api/jobs/import"),
        SourceCatalogItemDTO(name="Product Hunt", url="https://www.producthunt.com/", mode="oauth_optional", note="Uses PRODUCTHUNT_TOKEN GraphQL lookup or manual review"),
        SourceCatalogItemDTO(name="Fiverr", url="https://www.fiverr.com/categories/programming-tech", mode="manual_dto", note="Seller-account/Cloudflare gated; import briefs via POST /api/jobs/import"),
        SourceCatalogItemDTO(name="Upwork", url="https://www.upwork.com/nx/search/jobs/", mode="manual_dto", note="Account/Cloudflare gated; import briefs via POST /api/jobs/import"),
        SourceCatalogItemDTO(name="Contra", url="https://contra.com/opportunities", mode="manual_dto", note="Account required; import briefs via POST /api/jobs/import"),
        SourceCatalogItemDTO(name="Hubstaff Talent", url="https://hubstafftalent.net", mode="manual_review", note="Cloudflare/directory gated; review manually"),
        SourceCatalogItemDTO(name="Guru", url="https://www.guru.com/d/jobs/", mode="manual_dto", note="Cloudflare/account gated; import via POST /api/jobs/import"),
        SourceCatalogItemDTO(name="Indie Hackers", url="https://www.indiehackers.com/", mode="manual_discovery", note="Founder community; manual discovery"),
        SourceCatalogItemDTO(name="Workana", url="https://www.workana.com/jobs?category=it-programming", mode="manual_dto", note="Cloudflare/account gated; import via POST /api/jobs/import"),
        SourceCatalogItemDTO(name="LinkedIn Services", url="https://www.linkedin.com/services/", mode="manual_discovery", note="Login gated; manual outreach discovery"),
        SourceCatalogItemDTO(name="Crunchbase", url="https://www.crunchbase.com/discover/organization.companies", mode="manual_discovery", note="Cloudflare/subscription gated; manual discovery"),
    ]


class PphService:
    """Discovers leads & freelance jobs across all 16 SOURCE_CATALOG websites and persists to MongoDB."""

    def __init__(
        self,
        settings: Settings,
        repo: PphRepository,
        fetcher: Callable[..., str] | None = None,
        lead_repo: LeadRepository | None = None,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._lead_repo = lead_repo
        self._cooldowns = HostCooldownTracker(cooldown_seconds=120)
        self._fetcher = fetcher

    def target_countries(self, country_filter: str) -> set[str]:
        return self._target_countries(country_filter)

    def _target_countries(self, country_filter: str) -> set[str]:
        configured = tuple(self._settings.pph_countries) or ("United Kingdom", "United States")
        if country_filter == "uk":
            return {"United Kingdom"}
        if country_filter == "us":
            return {"United States"}
        return set(configured)

    def _fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        """Execute SSRF-safe bounded HTTP fetch or test stub."""
        if self._fetcher is not None:
            return self._fetcher(
                url,
                self._settings.pph_http_timeout_seconds,
                self._settings.pph_max_attempts,
                method=method,
                data=data,
                headers=headers,
            )
        return safe_http_request(
            url,
            timeout_seconds=self._settings.pph_http_timeout_seconds,
            max_attempts=self._settings.pph_max_attempts,
            user_agent=self._settings.external_user_agent,
            method=method,
            data=data,
            headers=headers,
            cooldown=self._cooldowns,
        )

    @staticmethod
    def parse_pph_projects(page_html: str) -> list[dict[str, Any]]:
        marker_pos = page_html.find(STATE_MARKER)
        if marker_pos < 0:
            raise ValueError("PeoplePerHour page no longer contains embedded project state.")
        state, _ = JSONDecoder().raw_decode(page_html[marker_pos + len(STATE_MARKER) :].lstrip())
        entities = state.get("entities") if isinstance(state, dict) else None
        projects = entities.get("projects") if isinstance(entities, dict) else None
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
            budget_text = (
                f"{currency.strip()} {budget}"
                if budget is not None and isinstance(currency, str) and currency.strip()
                else (str(budget) if budget is not None else "")
            )
            try:
                dto = ProjectListingDTO(
                    source="PeoplePerHour",
                    country=client.get("country") or "",
                    city=client.get("city") or "",
                    title=proj.get("title") or "",
                    project_type=proj.get("project_type") or "",
                    budget=budget_text,
                    posted_at=proj.get("posted_dt") or "",
                    proposal_count=proj.get("proposalCount"),
                    project_url=url,
                    description=desc,
                    status="open",
                )
            except ValidationError:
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
            url = ""
            for raw_href in card["links"]:
                candidate = urljoin(self._settings.twine_source_url, raw_href)
                if is_safe_http_url(candidate):
                    url = candidate
                    break
            if not url:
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
    def parse_wwr_rss_listings(
        rss_xml: str,
        countries: set[str],
        cutoff: datetime,
    ) -> list[ProjectListingDTO]:
        """Parse We Work Remotely public RSS items and keep non-full-time contract/freelance posts."""
        root = ET.fromstring(rss_xml)
        listings: list[ProjectListingDTO] = []
        for item in root.findall("./channel/item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            region = (item.findtext("region") or "").strip()
            job_type = (item.findtext("type") or "").strip()
            raw_desc = (item.findtext("description") or "").strip()
            clean_desc = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", raw_desc)).strip()
            if not title or not is_safe_http_url(link):
                continue

            combined = f"{title} {region} {job_type} {clean_desc}"
            if FULL_TIME_TERMS.search(combined):
                continue
            if not re.search(r"\b(?:contract|freelance|consultant|project|part-time)\b", combined, re.IGNORECASE):
                continue

            country = country_in_listing(f"{region} {title} {clean_desc}") or "United States"
            try:
                dto = ProjectListingDTO(
                    source="We Work Remotely",
                    country=country,
                    city=region,
                    title=title,
                    project_type="contract",
                    budget="",
                    posted_at=pub_date,
                    proposal_count="",
                    project_url=link,
                    description=clean_desc[:4000],
                    status="open",
                )
            except ValidationError:
                continue
            ok, _ = check_listing_eligibility(dto, countries, cutoff)
            if ok:
                listings.append(dto)
        return listings

    @staticmethod
    def parse_yc_oss_companies(raw_json: str, limit: int = 10) -> list[dict[str, Any]]:
        """Parse public Y Combinator company directory JSON into vetted B2B founder lead docs."""
        payload = json.loads(raw_json)
        if not isinstance(payload, list):
            return []
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        leads: list[dict[str, Any]] = []
        for idx, row in enumerate(payload, 1):
            if not isinstance(row, dict) or row.get("status") not in (None, "Active"):
                continue
            name = str(row.get("name") or "").strip()
            website = str(row.get("website") or row.get("url") or "").strip()
            if not name or not is_safe_http_url(website):
                continue
            tags = " ".join(str(t) for t in (row.get("tags") or []))
            one_liner = str(row.get("one_liner") or "").strip()
            slug = re.sub(r"[^a-z0-9_-]+", "_", (row.get("slug") or name).lower()).strip("_") or str(idx)
            leads.append({
                "lead_key": f"source_catalog_yc:{slug}",
                "batch": "source_catalog_yc",
                "segment": "Foreign / Startup Discovery",
                "rank": idx,
                "name": name,
                "location": str(row.get("all_locations") or "United States / Remote"),
                "category": str(row.get("industry") or tags or "YC Startup"),
                "channel": "Website / Founder Outreach",
                "email": "",
                "email_status": "Website Contact / LinkedIn Founder",
                "phone_or_social": str(row.get("batch") or ""),
                "website_or_link": website,
                "problems": [one_liner] if one_liner else [],
                "message_ready": "N",
                "email_subject": "",
                "email_body": "",
                "offer_anchor": "$35/hr or $350–700 trial",
                "status": "Not Sent",
                "next_step": "Review founder LinkedIn / contact page and draft custom pitch",
                "raw_source": "Y Combinator companies (yc-oss/api)",
                "imported_at": now_iso,
            })
            if len(leads) >= limit:
                break
        return leads

    @staticmethod
    def _parse_reddit_forhire(raw_json: str, countries: set[str], cutoff: datetime) -> list[ProjectListingDTO]:
        payload = json.loads(raw_json)
        children = ((payload.get("data") or {}).get("children") or []) if isinstance(payload, dict) else []
        listings: list[ProjectListingDTO] = []
        for child in children:
            post = child.get("data") or {}
            title = str(post.get("title") or "").strip()
            if not re.search(r"\[hiring\]", title, re.IGNORECASE):
                continue
            permalink = str(post.get("permalink") or "")
            url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else str(post.get("url") or "")
            if not is_safe_http_url(url):
                continue
            selftext = str(post.get("selftext") or "")
            created_utc = post.get("created_utc")
            posted_at = (
                datetime.fromtimestamp(float(created_utc), tz=timezone.utc).isoformat(timespec="seconds")
                if isinstance(created_utc, (int, float))
                else datetime.now(timezone.utc).isoformat(timespec="seconds")
            )
            country = country_in_listing(f"{title} {selftext}") or "United States"
            try:
                dto = ProjectListingDTO(
                    source="Reddit r/forhire",
                    country=country,
                    title=title,
                    project_type="contract",
                    posted_at=posted_at,
                    project_url=url,
                    description=selftext[:4000],
                )
            except ValidationError:
                continue
            ok, _ = check_listing_eligibility(dto, countries, cutoff)
            if ok:
                listings.append(dto)
        return listings

    @staticmethod
    def _parse_producthunt_posts(raw_json: str, limit: int = 10) -> list[dict[str, Any]]:
        payload = json.loads(raw_json)
        edges = (((payload.get("data") or {}).get("posts") or {}).get("edges") or []) if isinstance(payload, dict) else []
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        leads: list[dict[str, Any]] = []
        for idx, edge in enumerate(edges, 1):
            node = edge.get("node") or {}
            name = str(node.get("name") or "").strip()
            link = str(node.get("website") or node.get("url") or "").strip()
            if not name or not is_safe_http_url(link):
                continue
            slug = re.sub(r"[^a-z0-9_-]+", "_", (node.get("slug") or name).lower()).strip("_") or str(idx)
            tagline = str(node.get("tagline") or "").strip()
            leads.append({
                "lead_key": f"source_catalog_ph:{slug}",
                "batch": "source_catalog_ph",
                "segment": "Foreign / Startup Discovery",
                "rank": idx,
                "name": name,
                "location": "Remote / Global",
                "category": "Product Hunt Launch",
                "channel": "Website / Founder Outreach",
                "email": "",
                "email_status": "Website Contact / Founder X",
                "website_or_link": link,
                "problems": [tagline] if tagline else [],
                "message_ready": "N",
                "email_subject": "",
                "email_body": "",
                "offer_anchor": "$35/hr or $350–700 trial",
                "status": "Not Sent",
                "next_step": "Review launch product site and reach out to maker",
                "raw_source": "Product Hunt GraphQL",
                "imported_at": now_iso,
            })
            if len(leads) >= limit:
                break
        return leads

    @staticmethod
    def _parse_budget_usd(budget_text: str) -> float:
        text = (budget_text or "").replace(",", "").strip().upper()
        m = re.match(r"([A-Z]{3}|[$£€])\s*([0-9]+(?:\.[0-9]+)?)", text)
        if not m:
            return 0.0
        rate = FX_TO_USD.get(m.group(1))
        return 0.0 if rate is None else float(m.group(2)) * rate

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
            f"and direct communication throughout.\n\n{question}\n\nRegards,\n{signature}"
        )

    def persist_listings(self, listings: list[ProjectListingDTO], signature: str) -> tuple[int, int, int]:
        return self._persist_listings(listings, signature)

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

    def _scan_single_catalog_entry(
        self,
        item: SourceCatalogItemDTO,
        countries: set[str],
        cutoff: datetime,
    ) -> tuple[SourceCatalogStatusDTO, list[ProjectListingDTO], list[dict[str, Any]]]:
        name = item.name
        try:
            if name == "PeoplePerHour":
                html = self._fetch(item.url)
                found = self.extract_pph_listings(html, countries, cutoff)
                return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="ok", eligible_count=len(found), note=item.note), found, []
            if name == "Twine":
                html = self._fetch(item.url)
                found = self.parse_twine_listings(html, countries, cutoff)
                return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="ok", eligible_count=len(found), note=item.note), found, []
            if name == "We Work Remotely":
                found: list[ProjectListingDTO] = []
                rss_urls = [u for u in dict.fromkeys((self._settings.wwr_source_url, self._settings.wwr_fullstack_rss_url)) if u]
                for idx_u, rss_url in enumerate(rss_urls):
                    try:
                        xml_text = self._fetch(rss_url)
                        found.extend(self.parse_wwr_rss_listings(xml_text, countries, cutoff))
                    except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ET.ParseError):
                        if not found and idx_u == len(rss_urls) - 1:
                            raise
                deduped_wwr = list({x.project_url: x for x in found}.values())
                return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="ok", eligible_count=len(deduped_wwr), note=item.note), deduped_wwr, []
            if name == "Y Combinator companies":
                raw_json = self._fetch(self._settings.yc_oss_source_url)
                yc_leads = self.parse_yc_oss_companies(raw_json, limit=10)
                return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="ok", eligible_count=len(yc_leads), note=item.note), [], yc_leads
            if name == "Reddit r/forhire":
                if not self._settings.reddit_oauth_token:
                    return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="auth_required", note=item.note), [], []
                raw = self._fetch(
                    "https://oauth.reddit.com/r/forhire/new.json?limit=20",
                    headers={"Authorization": f"Bearer {self._settings.reddit_oauth_token}"},
                )
                found = self._parse_reddit_forhire(raw, countries, cutoff)
                return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="ok", eligible_count=len(found), note=item.note), found, []
            if name == "Freelancer.com":
                if not self._settings.freelancer_oauth_token:
                    return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="auth_required", note=item.note), [], []
                raw = self._fetch(
                    "https://www.freelancer.com/api/projects/0.1/projects/active/?limit=20&compact=true",
                    headers={"freelancer-oauth-v1": self._settings.freelancer_oauth_token},
                )
                data = json.loads(raw)
                projects = ((data.get("result") or {}).get("projects") or []) if isinstance(data, dict) else []
                found = []
                for p in projects:
                    seo = str(p.get("seo_url") or "")
                    link = f"https://www.freelancer.com/projects/{seo}" if seo else ""
                    if not is_safe_http_url(link):
                        continue
                    c_name = str(((p.get("location") or {}).get("country") or {}).get("name") or "United States")
                    ts_submit = p.get("time_submitted")
                    posted_at = (
                        datetime.fromtimestamp(float(ts_submit), tz=timezone.utc).isoformat(timespec="seconds")
                        if isinstance(ts_submit, (int, float))
                        else datetime.now(timezone.utc).isoformat(timespec="seconds")
                    )
                    try:
                        dto = ProjectListingDTO(
                            source="Freelancer.com",
                            country=c_name,
                            title=str(p.get("title") or "Freelancer Project"),
                            project_type="hourly" if p.get("type") == "hourly" else "fixed_price",
                            posted_at=posted_at,
                            project_url=link,
                            description=str(p.get("preview_description") or ""),
                        )
                    except ValidationError:
                        continue
                    ok, _ = check_listing_eligibility(dto, countries, cutoff)
                    if ok:
                        found.append(dto)
                return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="ok", eligible_count=len(found), note=item.note), found, []
            if name == "Product Hunt":
                if not self._settings.producthunt_token:
                    return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="auth_required", note=item.note), [], []
                query = '{"query":"{ posts(first: 10) { edges { node { name slug tagline url website } } } }"}'
                raw = self._fetch(
                    "https://api.producthunt.com/v2/api/graphql",
                    method="POST",
                    data=query.encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {self._settings.producthunt_token}",
                        "Content-Type": "application/json",
                    },
                )
                ph_leads = self._parse_producthunt_posts(raw, limit=10)
                return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="ok", eligible_count=len(ph_leads), note=item.note), [], ph_leads

            return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="manual_only", note=item.note), [], []
        except HTTPError as exc:
            status_val: Literal["blocked", "error"] = "blocked" if exc.code in {401, 403, 429} else "error"
            return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status=status_val, note=item.note, error=f"HTTP {exc.code}"), [], []
        except (URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError, ET.ParseError) as exc:
            return SourceCatalogStatusDTO(source=name, url=item.url, mode=item.mode, status="error", note=item.note, error=str(exc)), [], []

    def search_all_sources(
        self,
        *,
        country: Literal["uk", "us", "both"] = "both",
        days: int | None = None,
        signature: str | None = None,
        md_sync_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Fan out across all 16 SOURCE_CATALOG platforms + optional MD sync, persisting cleanly to MongoDB."""
        effective_days = days or self._settings.pph_default_days
        countries = self._target_countries(country)
        cutoff = datetime.now(timezone.utc) - timedelta(days=effective_days)
        sig = (signature or self._settings.default_signature).strip()
        catalog = build_source_catalog(self._settings)

        collected_jobs: list[ProjectListingDTO] = []
        collected_leads: list[dict[str, Any]] = []
        ordered_statuses: dict[str, SourceCatalogStatusDTO] = {}

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(
                    contextvars.copy_context().run,
                    self._scan_single_catalog_entry,
                    item,
                    countries,
                    cutoff,
                ): item.name
                for item in catalog
            }
            for fut in as_completed(futures):
                sname = futures[fut]
                st, jobs, leads = fut.result()
                ordered_statuses[sname] = st
                collected_jobs.extend(jobs)
                collected_leads.extend(leads)

        statuses = [ordered_statuses[item.name] for item in catalog]
        deduped_jobs = list({item.project_url: item for item in collected_jobs if item.project_url}.values())

        high = medium = skipped = 0
        if deduped_jobs:
            high, medium, skipped = self._persist_listings(deduped_jobs, sig)

        yc_ph_upserted = 0
        if collected_leads and self._lead_repo is not None:
            yc_ph_upserted = self._lead_repo.upsert_many(collected_leads)

        md_imported = 0
        md_files: dict[str, int] = {}
        if md_sync_fn is not None:
            try:
                md_res = md_sync_fn()
                md_imported = int(md_res.get("total_upserted_or_matched") or 0)
                md_files = dict(md_res.get("files_loaded") or {})
            except (OSError, ValueError) as exc:
                log_event(logger, "search_all_md_sync_error", level=logging.WARNING, error=type(exc).__name__)

        log_event(
            logger,
            "search_all_completed",
            catalog_total=len(catalog),
            jobs_saved=len(deduped_jobs),
            founder_leads_saved=yc_ph_upserted,
            md_leads_imported=md_imported,
        )

        return {
            "country": country,
            "days": effective_days,
            "catalog_total": len(catalog),
            "scanned_eligible": len(deduped_jobs),
            "uk_count": sum(1 for item in deduped_jobs if item.country == "United Kingdom"),
            "us_count": sum(1 for item in deduped_jobs if item.country == "United States"),
            "proposals_high": high,
            "proposals_medium": medium,
            "proposals_skipped": skipped,
            "manual_leads_imported": md_imported + yc_ph_upserted,
            "manual_files_loaded": md_files,
            "sources": [s.model_dump() for s in statuses],
            "proposals": self._repo.list_proposals(limit=100),
            "recent_leads": self._lead_repo.list_leads(limit=300) if self._lead_repo is not None else [],
        }

    def import_manual_projects(self, request: ManualProjectsImportRequestDTO) -> ManualProjectsImportResponseDTO:
        """Validate, normalize, filter, and persist manually collected listings directly to MongoDB (no CSV)."""
        countries = self._target_countries(request.country)
        cutoff = datetime.now(timezone.utc) - timedelta(days=request.days)
        sig = (request.signature or self._settings.default_signature).strip()

        eligible: list[ProjectListingDTO] = []
        rejected: list[dict[str, str]] = []
        for item in request.items:
            dto = item.to_listing_dto(request.default_source)
            ok, reason = check_listing_eligibility(dto, countries, cutoff)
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

    def update_proposal(self, project_url: str, payload: JobProposalUpdateDTO) -> dict[str, Any]:
        fields: dict[str, Any] = {"status": payload.status}
        if payload.proposal_body is not None:
            fields["proposal_body"] = payload.proposal_body
        updated = self._repo.update_proposal(project_url, fields)
        if updated is None:
            raise LookupError(f"Job proposal '{project_url}' was not found.")
        return updated
