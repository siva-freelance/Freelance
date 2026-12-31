"""Card-free business discovery (OSM Overpass + Photon + optional Geoapify), email extraction, Agent.md writer, and unified GET /api/search runner."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import contextvars
from datetime import datetime, timedelta, timezone
import http.client
import json
import logging
import re
from typing import Any, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlparse

from pydantic import ValidationError

from app.config.settings import Settings
from app.models.dtos import ProjectListingDTO, is_safe_http_url, normalize_template_placeholders
from app.models.repositories import LeadRepository, PlaybookRepository
from app.services.correlation import log_event
from app.services.http_client import HostCooldownTracker, is_public_http_url, safe_http_request
from app.services.outreach_service import validate_recipient
from app.services.pph_service import FULL_TIME_TERMS, check_listing_eligibility, country_in_listing

logger = logging.getLogger("freelance_mvc")

OSM_CATEGORY_TAGS: dict[str, list[tuple[str, str]]] = {
    "shops": [("shop", "*")],
    "shop": [("shop", "*")],
    "retail": [("shop", "*")],
    "boutique": [("shop", "clothes"), ("shop", "boutique")],
    "electronics": [("shop", "electronics"), ("shop", "mobile_phone")],
    "pharmacy": [("amenity", "pharmacy"), ("shop", "chemist")],
    "bakery": [("shop", "bakery")],
    "cafe": [("amenity", "cafe"), ("shop", "bakery")],
    "cafes": [("amenity", "cafe"), ("shop", "bakery")],
    "coffee": [("amenity", "cafe")],
    "clinic": [("amenity", "clinic"), ("amenity", "doctors"), ("amenity", "dentist"), ("healthcare", "clinic")],
    "clinics": [("amenity", "clinic"), ("amenity", "doctors"), ("amenity", "dentist"), ("healthcare", "clinic")],
    "dental": [("amenity", "dentist"), ("healthcare", "dentist")],
    "dentist": [("amenity", "dentist"), ("healthcare", "dentist")],
    "coaching": [("amenity", "school"), ("amenity", "college"), ("amenity", "training")],
    "tutoring": [("amenity", "school"), ("amenity", "training")],
    "plumber": [("craft", "plumber")],
    "plumbing": [("craft", "plumber")],
    "electrician": [("craft", "electrician")],
    "hvac": [("craft", "hvac")],
    "roofing": [("craft", "roofer")],
    "roofer": [("craft", "roofer")],
    "salon": [("shop", "hairdresser"), ("shop", "beauty")],
    "gym": [("leisure", "fitness_centre")],
    "restaurant": [("amenity", "restaurant")],
}

GEOAPIFY_CATEGORIES: dict[str, str] = {
    "shops": "commercial",
    "shop": "commercial",
    "retail": "commercial",
    "boutique": "commercial.clothing",
    "salon": "service.beauty",
    "cafe": "catering.cafe",
    "cafes": "catering.cafe",
    "clinic": "healthcare.clinic_or_praxis",
    "clinics": "healthcare.clinic_or_praxis",
    "dental": "healthcare.dentist",
    "dentist": "healthcare.dentist",
    "coaching": "education.school",
    "restaurant": "catering.restaurant",
    "plumber": "service",
    "roofing": "service",
}

KNOWN_INDIA_CITIES = {"chennai", "mumbai", "bengaluru", "bangalore", "hyderabad", "pune", "delhi", "kolkata"}

PLACEHOLDER_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "wixpress.com", "sentry.io"}
IGNORED_EMAIL_PREFIXES = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon")
IGNORED_DOMAIN_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".woff", ".woff2", ".css", ".js", ".json", ".xml", ".pdf", ".min",
)


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", value.strip().lower()).strip("_") or "item"


def _singular_match_token(business_type: str) -> str:
    tok = business_type.strip().lower()
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith("s") and not tok.endswith("ss") and len(tok) > 3:
        return tok[:-1]
    return tok


def _sanitize_no_price(text: str) -> str:
    """Strip monetary prices/currency amounts from Agent.md Writer first-touch drafts."""
    cleaned = re.sub(r"[₹$£€]\s?[\d,]+(?:\s*[–-]\s*[₹$£€]?\s?[\d,]+)?", "", text)
    return re.sub(r"\s+", " ", cleaned).strip(" ,.-") or "conversion landing page in 5 days"


def _extract_public_email(raw_text: str) -> str:
    """Extract first valid public contact email from mailto links or visible contact text."""
    clean_html = re.sub(r"<(script|style)\b[^>]*>[\s\S]*?</\1>", " ", raw_text, flags=re.IGNORECASE)
    mailto_candidates = re.findall(r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", clean_html, re.IGNORECASE)
    text_candidates = re.findall(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", clean_html)
    for addr in [*mailto_candidates, *text_candidates]:
        low = addr.strip().lower()
        local, domain = low.split("@", 1)
        if any(local == p or local.startswith(f"{p}+") for p in IGNORED_EMAIL_PREFIXES):
            continue
        if any(domain == d or domain.endswith(f".{d}") for d in PLACEHOLDER_EMAIL_DOMAINS):
            continue
        if domain.endswith(IGNORED_DOMAIN_SUFFIXES):
            continue
        ok, _ = validate_recipient(low)
        if ok:
            return low
    return ""


def _origin_tuple(url: str) -> tuple[str, str, int]:
    p = urlparse(url)
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _find_contact_subpage_url(base_url: str, html_body: str) -> str:
    """Pick one safe strictly same-origin <a> contact/about subpage URL when homepage lacks an email."""
    base_origin = _origin_tuple(base_url)
    base_doc = base_url.split("#", 1)[0].rstrip("/")
    if not base_origin[1]:
        return ""
    anchor_hrefs = re.findall(r"<a\b[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"']", html_body, re.IGNORECASE)
    for priority_token in ("contact", "about", "connect"):
        for raw_href in anchor_hrefs:
            href_clean = raw_href.strip()
            if not href_clean or href_clean.startswith("#") or priority_token not in href_clean.lower():
                continue
            resolved = urljoin(base_url, href_clean)
            if resolved.split("#", 1)[0].rstrip("/") == base_doc:
                continue
            if urlparse(resolved).path.lower().endswith(IGNORED_DOMAIN_SUFFIXES):
                continue
            if not is_public_http_url(resolved, resolve_dns=False):
                continue
            if _origin_tuple(resolved) == base_origin:
                return resolved
    return ""


def _merge_contact_strings(*values: str) -> str:
    """Combine phone/WhatsApp/social snippets preserving order without duplicates."""
    seen: set[str] = set()
    parts: list[str] = []
    for raw in values:
        for token in str(raw or "").split("|"):
            cleaned = token.strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                parts.append(cleaned)
    return " | ".join(parts[:5])


def _format_osm_contacts(tags: dict[str, Any]) -> str:
    """Collect phone, mobile, WhatsApp, Instagram, and Facebook handles from OSM tags."""
    items: list[str] = []
    phone_val = str(
        tags.get("phone")
        or tags.get("contact:phone")
        or tags.get("contact:mobile")
        or tags.get("mobile")
        or tags.get("phone:mobile")
        or ""
    ).strip()
    if phone_val:
        items.append(phone_val)
    wa_val = str(tags.get("contact:whatsapp") or tags.get("whatsapp") or "").strip()
    if wa_val:
        items.append(wa_val if "wa.me" in wa_val.lower() else f"WhatsApp: {wa_val}")
    ig_val = str(tags.get("contact:instagram") or tags.get("instagram") or "").strip()
    if ig_val:
        items.append(ig_val if "instagram.com" in ig_val.lower() else f"IG: {ig_val}")
    fb_val = str(tags.get("contact:facebook") or tags.get("facebook") or "").strip()
    if fb_val:
        items.append(fb_val if "facebook.com" in fb_val.lower() else f"FB: {fb_val}")
    return _merge_contact_strings(*items)


def _extract_fallback_contacts(raw_text: str, base_url: str = "") -> str:
    """Extract tel:, WhatsApp, Instagram, Facebook, or /contact links when email is missing."""
    clean_html = re.sub(r"<(script|style)\b[^>]*>[\s\S]*?</\1>", " ", raw_text, flags=re.IGNORECASE)
    found: list[str] = []

    for tel_raw in re.findall(r'href=["\']tel:([^"\']+)["\']', clean_html, re.IGNORECASE):
        tel_clean = re.sub(r"\s+", " ", tel_raw.split("?", 1)[0]).strip()
        if len(re.sub(r"\D", "", tel_clean)) >= 7:
            found.append(tel_clean)
            break

    for wa_url in re.findall(r'https?://(?:wa\.me|api\.whatsapp\.com)/[^\s"\'<>]+', clean_html, re.IGNORECASE):
        if is_safe_http_url(wa_url):
            found.append(wa_url.rstrip('.,;)'))
            break

    for social_url in re.findall(
        r'href=["\'](https?://(?:www\.)?(?:instagram\.com|facebook\.com|fb\.com)/[^"\']+)["\']',
        clean_html,
        re.IGNORECASE,
    ):
        low = social_url.lower()
        if any(bad in low for bad in ("sharer", "share.php", "/tr?", "/plugins/", "/intent/", "dialog/share")):
            continue
        if is_safe_http_url(social_url):
            found.append(social_url)
            if len(found) >= 4:
                break

    if not found and base_url:
        contact_url = _find_contact_subpage_url(base_url, clean_html)
        if contact_url:
            found.append(f"Contact: {contact_url}")

    return _merge_contact_strings(*found)


def _classify_non_email_channel(phone_or_social: str) -> tuple[str, str, str]:
    """Derive outreach channel label, status, and next_step when no public email was captured."""
    low = (phone_or_social or "").lower()
    if "whatsapp" in low or "wa.me" in low:
        return (
            "Phone / WhatsApp",
            "No Public Email — Phone / Contact Found",
            "Message via WhatsApp / phone number and share mockup",
        )
    if re.search(r"\d{7,}", phone_or_social or ""):
        return (
            "Phone / Call",
            "No Public Email — Phone / Contact Found",
            "Call business number or ask for email to send draft",
        )
    if phone_or_social.strip():
        return (
            "Social DM / Contact",
            "No Public Email — Phone / Contact Found",
            "Reach out via Instagram/Facebook/contact page and send draft",
        )
    return (
        "Website / Map Link",
        "No Public Email Found",
        "Verify contact channel and prepare mockup",
    )


def _merge_preserved_lead_fields(new_doc: dict[str, Any], prev: dict[str, Any] | None) -> dict[str, Any]:
    """Preserve previously verified emails and existing drafts/workflow state across re-discovery cycles."""
    if not prev:
        return new_doc
    merged = dict(new_doc)
    prev_email = str(prev.get("email") or "").strip()
    if not merged.get("email") and prev_email:
        merged["email"] = prev_email
        merged["email_status"] = str(prev.get("email_status") or "Email Found")
        merged["channel"] = str(prev.get("channel") or "Email")
    if not merged.get("phone_or_social") and prev.get("phone_or_social"):
        merged["phone_or_social"] = str(prev["phone_or_social"])
    has_prev_draft = bool(isinstance(prev.get("email_body"), str) and prev["email_body"].strip())
    if prev.get("status", "Not Sent") != "Not Sent" or has_prev_draft:
        merged["email_subject"] = str(prev.get("email_subject") or "")
        merged["email_body"] = str(prev.get("email_body") or "")
        merged["message_ready"] = str(prev.get("message_ready") or ("Y" if merged["email_body"] else "N"))
        if prev.get("offer_anchor"):
            merged["offer_anchor"] = str(prev["offer_anchor"])
    return merged


def _clamp_under_80_words(body: str, signature: str) -> str:
    signature = signature.strip() or "Siva"
    closing = f"\n\nRegards,\n{signature}"
    max_body_words = 79 - len(f"Regards {signature}".split())
    words = body.split()
    if len(words) > max_body_words:
        call_to_action = "Open to seeing a quick demo?"
        body_word_limit = max_body_words - len(call_to_action.split())
        trimmed = " ".join(words[:body_word_limit]).rstrip(",;:-.?!")
        body = f"{trimmed}. {call_to_action}"
    return f"{body.rstrip()}{closing}"


def _build_closer_rows(offer: str) -> list[list[str]]:
    return [
        [
            "How much?",
            f"Depending on whether you need just a conversion landing page or WhatsApp/form automation, starter setups run {offer}. Can we do a quick 15-min call so I can quote exact scope?",
        ],
        [
            "Send your portfolio",
            "Since I'm putting together fresh local case studies right now, I'll share a working live demo tailored to your business before asking for any deposit. Does a 15-min walkthrough tomorrow work?",
        ],
        [
            "Not right now",
            "Totally fair—when is a better week to revisit, or would you like a quick 15-min audit recap you can keep for later?",
        ],
        [
            "We already have someone",
            "Glad you have help already. If you ever want a 15-min second opinion on mobile booking conversions or backup delivery, happy to share notes.",
        ],
        [
            "How long will it take?",
            "A focused conversion landing page goes live in 5 days, with preview links by Day 2. Can we hop on a 15-min call to lock your top page goals?",
        ],
        [
            "Interested, tell me more",
            "Great—I'll fix the mobile/booking gap first so visitors turn into calls or WhatsApp leads in 5 days. Are you free for a quick 15-min call today or tomorrow at 4 PM?",
        ],
    ]


def _osm_tag_clauses(business_type: str) -> list[tuple[str, str]]:
    key = business_type.strip().lower()
    for token, tags in OSM_CATEGORY_TAGS.items():
        if token in key:
            return tags
    safe_val = re.sub(r"[^a-z0-9_]+", "", key) or "clinic"
    return [("amenity", safe_val), ("shop", safe_val), ("craft", safe_val)]


class BusinessSearchService:
    """Finds real local businesses via card-free OSM Overpass/Photon/Geoapify, audits sites, and generates Agent.md outreach templates."""

    def __init__(
        self,
        settings: Settings,
        lead_repo: LeadRepository,
        playbook_repo: PlaybookRepository,
        http_fn: Callable[..., str] | None = None,
    ) -> None:
        self._settings = settings
        self._leads = lead_repo
        self._playbooks = playbook_repo
        self._http_fn = http_fn
        self._cooldowns = HostCooldownTracker(cooldown_seconds=120)

    def _request(
        self,
        url: str,
        timeout_seconds: int,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        max_attempts: int = 2,
    ) -> str:
        if self._http_fn is not None:
            return self._http_fn(
                url,
                timeout_seconds,
                self._settings.external_user_agent,
                method=method,
                data=data,
                headers=headers,
            )
        return safe_http_request(
            url,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            user_agent=self._settings.external_user_agent,
            method=method,
            data=data,
            headers=headers,
            cooldown=self._cooldowns,
        )

    def _geocode_city(self, query_text: str) -> tuple[float, float, str] | None:
        url = f"{self._settings.photon_api_url}?{urlencode({'q': query_text, 'limit': 1})}"
        raw = self._request(url, min(10, self._settings.network_timeout_seconds))
        payload = json.loads(raw)
        features = payload.get("features") if isinstance(payload, dict) else None
        if not features:
            return None
        coords = (features[0].get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            return None
        lon, lat = float(coords[0]), float(coords[1])
        props = features[0].get("properties") or {}
        label = ", ".join(str(props[k]) for k in ("name", "state", "country") if props.get(k))
        return lat, lon, label or query_text

    def discover_businesses(
        self,
        *,
        city: str,
        business_type: str,
        region_hint: str = "",
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], str, list[str]]:
        """Query Geoapify (if key set) or OSM Photon + Overpass for real local businesses."""
        warnings: list[str] = []
        hint = region_hint or ("India" if city.strip().lower() in KNOWN_INDIA_CITIES else "")
        geocode_query = f"{city}, {hint}" if hint and hint.lower() not in city.lower() else city

        try:
            coords = self._geocode_city(geocode_query)
        except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"Geocoder lookup failed ({type(exc).__name__}): {exc}")
            return [], "none", warnings

        if coords is None:
            warnings.append(f"Could not geocode '{geocode_query}'.")
            return [], "none", warnings

        lat, lon, resolved_label = coords

        if self._settings.geoapify_api_key:
            try:
                cat = GEOAPIFY_CATEGORIES.get(business_type.strip().lower(), "commercial,healthcare,catering,service")
                qs = urlencode({
                    "categories": cat,
                    "filter": f"circle:{lon},{lat},12000",
                    "limit": min(limit, 50),
                    "apiKey": self._settings.geoapify_api_key,
                })
                raw = self._request(f"{self._settings.geoapify_places_url}?{qs}", self._settings.network_timeout_seconds)
                feats = json.loads(raw).get("features") or []
                out: list[dict[str, Any]] = []
                for idx, feat in enumerate(feats, 1):
                    props = feat.get("properties") or {}
                    name = str(props.get("name") or "").strip()
                    if not name:
                        continue
                    website = str(props.get("website") or "").strip()
                    safe_web = website if is_safe_http_url(website) else ""
                    contact = props.get("contact") or {}
                    raw_email = str(contact.get("email") or "").strip().lower()
                    valid_email = raw_email if validate_recipient(raw_email)[0] else ""
                    fallback_contact = _merge_contact_strings(
                        str(contact.get("phone") or ""),
                        str(contact.get("mobile") or ""),
                    )
                    out.append({
                        "rank": idx,
                        "name": name,
                        "category": business_type,
                        "city": city,
                        "resolved_location": str(props.get("formatted") or resolved_label),
                        "website_url": safe_web,
                        "website_or_link": safe_web or f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}",
                        "phone": fallback_contact,
                        "email": valid_email,
                        "source": "Geoapify Places (OSM)",
                    })
                return out[:limit], "geoapify", warnings
            except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
                warnings.append(f"Geoapify fallback to Overpass ({type(exc).__name__}).")

        clauses = "\n".join(
            (
                f'  nwr["{k}"]["name"](around:10000,{lat:.5f},{lon:.5f});'
                if v == "*"
                else f'  nwr["{k}"="{v}"]["name"](around:10000,{lat:.5f},{lon:.5f});'
            )
            for k, v in _osm_tag_clauses(business_type)
        )
        overpass_ql = f"[out:json][timeout:25];\n(\n{clauses}\n);\nout center {min(max(limit * 2, 30), 200)};"
        try:
            raw = self._request(
                self._settings.overpass_api_url,
                min(25, self._settings.network_timeout_seconds),
                method="POST",
                data=urlencode({"data": overpass_ql}).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            elements = json.loads(raw).get("elements") or []
        except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"Overpass lookup failed ({type(exc).__name__}): {exc}")
            return [], "none", warnings

        seen_names: set[str] = set()
        results: list[dict[str, Any]] = []
        for el in elements:
            tags = el.get("tags") or {}
            name = str(tags.get("name") or "").strip()
            if not name or name.lower() in seen_names:
                continue
            seen_names.add(name.lower())
            raw_web = str(tags.get("website") or tags.get("contact:website") or "").strip()
            if raw_web and not raw_web.startswith(("http://", "https://")):
                raw_web = f"https://{raw_web}"
            safe_web = raw_web if is_safe_http_url(raw_web) else ""
            raw_email = str(tags.get("email") or tags.get("contact:email") or "").strip().lower()
            valid_email = raw_email if validate_recipient(raw_email)[0] else ""
            osm_type = str(el.get("type") or "node")
            osm_id = el.get("id")
            osm_link = f"https://www.openstreetmap.org/{osm_type}/{osm_id}" if osm_id else ""
            phone = _format_osm_contacts(tags)
            results.append({
                "rank": len(results) + 1,
                "name": name,
                "category": business_type,
                "city": city,
                "resolved_location": resolved_label,
                "website_url": safe_web,
                "website_or_link": safe_web or osm_link,
                "phone": phone,
                "email": valid_email,
                "source": "OpenStreetMap Overpass",
            })
            if len(results) >= limit:
                break
        return results, "osm_overpass", warnings

    def audit_website_details(
        self,
        website_url: str,
        *,
        existing_email: str = "",
        existing_contact: str = "",
    ) -> tuple[Literal["verified", "unverified", "no_website"], list[str], int, str, str]:
        """Inspect reachable website cleanly (SSRF-safe email + phone/WhatsApp/social fallback extraction)."""
        if not website_url:
            return (
                "no_website",
                [
                    "No standalone website listed (customers cannot browse services or book online)",
                    "Missing direct booking / lead form captured from search",
                ],
                95,
                existing_email,
                existing_contact,
            )
        try:
            body = self._request(website_url, min(6, self._settings.network_timeout_seconds), max_attempts=1)
        except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError):
            return (
                "unverified",
                [
                    "Site check timed out or blocked automated audit — UNVERIFIED",
                    "Manual mobile speed and booking-CTA check required — UNVERIFIED",
                ],
                65,
                existing_email,
                existing_contact,
            )

        low = body.lower()
        problems: list[str] = []
        if website_url.lower().startswith("http://"):
            problems.append("Runs over unencrypted HTTP (browser shows Not Secure warning)")
        if "viewport" not in low:
            problems.append("Missing mobile viewport tag (cramped layout on phones)")
        if not any(tok in low for tok in ("book", "appointment", "whatsapp", "schedule", "contact")):
            problems.append("No clear Book / WhatsApp / Contact action above the fold")
        if "<form" not in low:
            problems.append("No fast on-page inquiry form for visitors ready to inquire")
        if not problems:
            problems = [
                "Needs clearer first-screen conversion CTA for mobile visitors",
                "Can streamline appointment/lead capture automation",
            ]
        found_email = existing_email or _extract_public_email(body)
        home_contacts = _extract_fallback_contacts(body, website_url)
        sub_contacts = ""
        if not found_email:
            contact_url = _find_contact_subpage_url(website_url, body)
            if contact_url:
                try:
                    sub_body = self._request(contact_url, min(5, self._settings.network_timeout_seconds), max_attempts=1)
                    found_email = _extract_public_email(sub_body)
                    sub_contacts = _extract_fallback_contacts(sub_body, contact_url)
                except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError):
                    sub_contacts = f"Contact: {contact_url}"
        resolved_contacts = _merge_contact_strings(existing_contact, home_contacts, sub_contacts)
        ease_score = 72 + min(len(problems) * 6, 20)
        return "verified", problems[:2], ease_score, found_email, resolved_contacts

    def audit_website(
        self,
        website_url: str,
        *,
        existing_email: str = "",
    ) -> tuple[Literal["verified", "unverified", "no_website"], list[str], int, str]:
        """Inspect reachable website cleanly (SSRF-safe + email extraction); mark failed fetches UNVERIFIED."""
        v_status, problems, ease, email, _contacts = self.audit_website_details(
            website_url,
            existing_email=existing_email,
        )
        return v_status, problems, ease, email

    @staticmethod
    def draft_writer_message(
        *,
        index: int,
        name: str,
        city: str,
        category: str,
        problem: str,
        offer_short: str,
        service: str,
        signature: str = "Siva",
    ) -> tuple[str, str, int]:
        """Generate distinct <80-word outreach message obeying every Agent.md rule."""
        clean_prob = problem.replace(" — UNVERIFIED", "").strip().rstrip(".").lower()
        primary_service = service.split(",")[0].strip().lower() or "website"
        win_phrase = _sanitize_no_price(offer_short.split(",")[0].strip())
        variant = index % 5

        if variant == 0:
            subject = f"Quick booking fix for {name}"
            body = (
                f"Hi {name} team,\n\n"
                f"While looking up {category or 'local'} listings in {city}, I noticed {clean_prob}, "
                "which costs you mobile visitors ready to book.\n\n"
                f"I build conversion-focused {primary_service} setups ({win_phrase}) so inquiries convert in two clicks.\n\n"
                "Open to seeing a 2-screen mockup this week?"
            )
        elif variant == 1:
            subject = f"{name} — quick mobile lead idea"
            body = (
                f"Hello {name},\n\n"
                f"Checked your {city} presence and spotted {clean_prob}. When local customers hit friction there, "
                "many bounce to the next listing.\n\n"
                f"I can ship a lightweight conversion page ({win_phrase}) wired straight to WhatsApp or booking inquiries.\n\n"
                "Would you like me to share a rough homepage preview?"
            )
        elif variant == 2:
            subject = f"Idea for {name}'s inquiry flow"
            body = (
                f"Hi team at {name},\n\n"
                f"Noticed in your {city} listing: {clean_prob}. That makes it harder for busy local customers to book on their phone.\n\n"
                f"I help businesses ship fast {primary_service} workflows and automated intake forms.\n\n"
                "Mind if I send a 1-page sample layout tailored to your services?"
            )
        elif variant == 3:
            subject = f"{city} search gap at {name}"
            body = (
                f"Hi {name} team,\n\n"
                f"Looking at {name} in {city}, it stands out that {clean_prob}. Potential customers searching nearby often drop off before calling.\n\n"
                f"I create fast-loading {primary_service} pages with instant quote/appointment buttons ({win_phrase}).\n\n"
                "Interested in a quick before-and-after concept?"
            )
        else:
            subject = f"Saving lost inquiries at {name}"
            body = (
                f"Hello {name} team,\n\n"
                f"Quick observation from checking your {city} profile: {clean_prob}. That usually leaks warm inquiries after hours.\n\n"
                f"We build focused {win_phrase} funnels with mobile booking capture.\n\n"
                "Should I send over a short working demo to look at?"
            )

        body = _clamp_under_80_words(body, signature)
        return subject, body, len(body.split())

    def fill_missing_email_templates(
        self,
        *,
        offer: str,
        service: str,
    ) -> int:
        """Generate tailored template emails in MongoDB for any Not Sent leads lacking a subject/body."""
        pending_leads = self._leads.list_leads(status="Not Sent", limit=1000)
        updates: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

        for idx, doc in enumerate(pending_leads):
            has_subj = isinstance(doc.get("email_subject"), str) and bool(doc["email_subject"].strip())
            has_body = isinstance(doc.get("email_body"), str) and bool(doc["email_body"].strip())
            if has_subj and has_body:
                if "[your name]" in doc["email_body"].lower():
                    updated_doc = dict(doc)
                    updated_doc["email_body"] = normalize_template_placeholders(
                        doc["email_body"],
                        self._settings.default_signature,
                    )
                    updates.append(updated_doc)
                continue

            name = str(doc.get("name") or "").strip()
            if not name:
                continue
            city = str(doc.get("location") or "your city").strip()
            category = str(doc.get("category") or "local business").strip()
            problems = doc.get("problems")
            first_problem = (
                str(problems[0])
                if isinstance(problems, list) and problems
                else "missing fast mobile booking and conversion clarity"
            )
            subj, body, _wc = self.draft_writer_message(
                index=idx,
                name=name,
                city=city,
                category=category,
                problem=first_problem,
                offer_short=offer,
                service=service,
                signature=self._settings.default_signature,
            )
            updated_doc = dict(doc)
            updated_doc.update({
                "email_subject": subj,
                "email_body": body,
                "message_ready": "Y",
                "template_generated_at": now_iso,
            })
            updates.append(updated_doc)

        if not updates:
            return 0
        self._leads.upsert_many(updates)
        return len(updates)

    def run_agent_workflow(
        self,
        *,
        city: str,
        business_type: str,
        service: str,
        offer: str,
        proof: str = "none yet",
        limit: int = 10,
        writer_top_n: int = 10,
        source_mode: Literal["auto", "live_osm", "db_only"] = "auto",
        persist: bool = True,
        region_hint: str = "",
    ) -> dict[str, Any]:
        """Execute Agent.md 4-stage pipeline, audit websites in parallel, and persist new leads."""
        warnings: list[str] = []
        if not proof.strip() or proof.strip().lower() == "none yet":
            warnings.append("Proof is marked 'none yet'; Closer scripts use live working demos instead of case studies.")

        discovered: list[dict[str, Any]] = []
        provider_used = "db_cache"

        if source_mode in {"auto", "live_osm"}:
            discovered, provider_used, w = self.discover_businesses(
                city=city,
                business_type=business_type,
                region_hint=region_hint,
                limit=limit,
            )
            warnings.extend(w)

        if source_mode in {"auto", "db_only"}:
            city_low = city.lower()
            cat_tok = _singular_match_token(business_type)
            seen_names = {d["name"].lower() for d in discovered}
            for doc in self._leads.list_leads(limit=200):
                loc = str(doc.get("location") or "").lower()
                cat = str(doc.get("category") or "").lower()
                if city_low in loc and (cat_tok in cat or not cat_tok):
                    name = str(doc.get("name") or "").strip()
                    if not name or name.lower() in seen_names:
                        continue
                    seen_names.add(name.lower())
                    discovered.append({
                        "rank": len(discovered) + 1,
                        "name": name,
                        "category": str(doc.get("category") or business_type),
                        "city": city,
                        "resolved_location": str(doc.get("location") or city),
                        "website_url": str(doc.get("website_or_link") or ""),
                        "website_or_link": str(doc.get("website_or_link") or ""),
                        "phone": str(doc.get("phone_or_social") or doc.get("email") or ""),
                        "email": str(doc.get("email") or ""),
                        "source": f"MongoDB ({doc.get('batch', 'cached')})",
                        "existing_lead_key": str(doc.get("lead_key") or ""),
                    })
                    if len(discovered) >= limit:
                        break
            if provider_used == "none" and discovered:
                provider_used = "mongodb_existing"

        subset = discovered[:limit]
        stored_by_key = {
            str(d["lead_key"]): d
            for d in self._leads.list_leads(limit=500)
            if d.get("lead_key")
        }
        existing_keys = {str(b["existing_lead_key"]) for b in subset if b.get("existing_lead_key")}

        # Audit discovered websites concurrently via bounded thread pool
        audit_results: dict[int, tuple[Literal["verified", "unverified", "no_website"], list[str], int, str, str]] = {}
        if source_mode == "db_only":
            for i, b in enumerate(subset):
                audit_results[i] = (
                    "no_website" if not b.get("website_url") else "unverified",
                    ["Not live-checked in db_only mode — UNVERIFIED"] if b.get("website_url") else ["No website listed"],
                    75 if b.get("website_url") else 95,
                    str(b.get("email") or ""),
                    str(b.get("phone") or ""),
                )
        else:
            with ThreadPoolExecutor(max_workers=5) as pool:
                futs = {
                    pool.submit(
                        contextvars.copy_context().run,
                        self.audit_website_details,
                        b.get("website_url", ""),
                        existing_email=str(b.get("email") or ""),
                        existing_contact=str(b.get("phone") or ""),
                    ): i
                    for i, b in enumerate(subset)
                }
                for fut in as_completed(futs):
                    idx_key = futs[fut]
                    audit_results[idx_key] = fut.result()

        audited: list[dict[str, Any]] = []
        batch_slug = f"agent_{_slugify(city)}_{_slugify(business_type)}"
        for i, biz in enumerate(subset):
            v_status, problems, ease, resolved_email, resolved_contacts = audit_results[i]
            lead_key = str(
                biz.get("existing_lead_key")
                or f"{batch_slug}:{_slugify(biz['name'])[:40]}"
            )
            audited.append({
                "orig_idx": i + 1,
                "lead_key": lead_key,
                "name": biz["name"],
                "category": biz.get("category") or business_type,
                "city": city,
                "website_or_link": biz.get("website_or_link") or "",
                "phone_or_social": resolved_contacts or (biz.get("phone") or ""),
                "email": resolved_email,
                "source": biz["source"],
                "verification_status": v_status,
                "problems": problems,
                "ease_score": ease,
                "visible_gap": problems[0] if problems else "Website / booking audit needed",
            })

        audited.sort(key=lambda item: (-item["ease_score"], item["orig_idx"]))
        writer_rows: list[dict[str, Any]] = []
        docs_to_persist: list[dict[str, Any]] = []
        final_items: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

        for ordinal, item in enumerate(audited, 1):
            subj = ""
            body = ""
            wc = 0
            ready = "N"
            next_step = "Verify contact channel and prepare mockup"
            if ordinal <= writer_top_n:
                subj, body, wc = self.draft_writer_message(
                    index=ordinal - 1,
                    name=item["name"],
                    city=city,
                    category=item["category"],
                    problem=item["problems"][0] if item["problems"] else "missing booking flow",
                    offer_short=offer,
                    service=service,
                    signature=self._settings.default_signature,
                )
                ready = "Y"
                next_step = (
                    "Ready to email via POST /api/search/send"
                    if item["email"]
                    else "Verify business email/Instagram and send draft"
                )
                writer_rows.append({
                    "rank": ordinal,
                    "business": item["name"],
                    "email": item["email"],
                    "subject": subj,
                    "message": body,
                    "word_count": wc,
                })

            final_item = {
                "rank": ordinal,
                "lead_key": item["lead_key"],
                "name": item["name"],
                "category": item["category"],
                "city": city,
                "website_or_link": item["website_or_link"],
                "phone_or_social": item["phone_or_social"],
                "email": item["email"],
                "source": item["source"],
                "verification_status": item["verification_status"],
                "problems": item["problems"],
                "ease_score": item["ease_score"],
                "message_ready": ready,
                "email_subject": subj,
                "email_body": body,
                "word_count": wc,
                "next_step": next_step,
            }
            final_items.append(final_item)

            if item["lead_key"] not in existing_keys:
                prev = stored_by_key.get(item["lead_key"])
                if item["email"]:
                    channel_label = "Email"
                    email_status = "Email Found (Website/OSM)"
                    eff_next_step = next_step
                else:
                    channel_label, email_status, eff_next_step = _classify_non_email_channel(
                        item["phone_or_social"]
                    )
                docs_to_persist.append(_merge_preserved_lead_fields({
                    "lead_key": item["lead_key"],
                    "batch": batch_slug,
                    "segment": f"Agent.md Local SMB ({city})",
                    "rank": ordinal,
                    "name": item["name"],
                    "location": city,
                    "category": item["category"],
                    "channel": channel_label,
                    "email": item["email"],
                    "email_status": email_status,
                    "phone_or_social": item["phone_or_social"],
                    "website_or_link": item["website_or_link"],
                    "problems": item["problems"],
                    "message_ready": ready,
                    "email_subject": subj,
                    "email_body": body,
                    "offer_anchor": offer,
                    "status": "Not Sent",
                    "next_step": eff_next_step,
                    "raw_source": f"GET /api/search ({item['source']})",
                    "imported_at": now_iso,
                }, prev))

        persisted = 0
        if persist and docs_to_persist:
            persisted = self._leads.upsert_many(docs_to_persist)
        if persist and final_items:
            self._playbooks.upsert_one({
                "playbook_key": "agent_md_closer_and_followups",
                "source": "Agent.md GET /api/search",
                "sheet": "Closer Playbook",
                "rows": _build_closer_rows(offer),
                "imported_at": now_iso,
            })

        return {
            "about_me": {"service": service, "city": city, "businesses": business_type, "starter_offer": offer, "proof": proof},
            "source_mode": source_mode,
            "provider_used": provider_used,
            "lead_hunter": [
                {
                    "rank": i,
                    "name": b["name"],
                    "category": b.get("category", business_type),
                    "link": b.get("website_or_link", ""),
                    "visible_gap": audited[i - 1]["visible_gap"] if i - 1 < len(audited) else "",
                    "email": b.get("email", ""),
                    "source": b.get("source", provider_used),
                }
                for i, b in enumerate(subset, 1)
            ],
            "auditor": [
                {
                    "rank": item["rank"],
                    "business": item["name"],
                    "verification_status": item["verification_status"],
                    "ease_score": item["ease_score"],
                    "problems": item["problems"],
                }
                for item in final_items
            ],
            "writer": writer_rows,
            "closer": {
                "objection_replies": [{"objection": r[0], "reply": r[1]} for r in _build_closer_rows(offer)],
                "followup_plan": {
                    "day_3": "Follow up in 2 lines referencing the same gap and offer a 15-min call slot.",
                    "day_7": "Final polite bump sharing a 1-sentence quick win; close thread if no reply.",
                },
            },
            "summary_table": [
                {
                    "Business": item["name"],
                    "Problem": "; ".join(item["problems"]),
                    "Message ready (Y/N)": item["message_ready"],
                    "Next step": item["next_step"],
                }
                for item in final_items
            ],
            "items": final_items,
            "persisted_to_db": persisted,
            "warnings": warnings,
        }

    def _select_city_category_pairs(self, *, full_rotation: bool = False) -> list[tuple[str, str]]:
        """Pick rotating (city, business_type) slice via persistent playbook cursor so 24/7 cycles span all hubs."""
        cities = list(self._settings.search_cities) or ["Chennai", "Bengaluru"]
        btypes = list(self._settings.search_business_types) or ["clinics"]
        all_pairs = [(city, btype) for city in cities for btype in btypes]
        slice_size = max(1, int(getattr(self._settings, "search_pairs_per_cycle", 4)))
        if full_rotation or len(all_pairs) <= slice_size:
            return all_pairs

        offset = 0
        try:
            for pb in self._playbooks.list_all():
                if pb.get("playbook_key") == "agent_search_cursor":
                    for row in pb.get("rows") or []:
                        if len(row) >= 2 and row[0] == "cursor":
                            offset = int(row[1]) % len(all_pairs)
                            break
                    break
        except (ValueError, TypeError):
            offset = 0

        selected = [all_pairs[(offset + i) % len(all_pairs)] for i in range(slice_size)]
        next_offset = (offset + slice_size) % len(all_pairs)
        self._playbooks.upsert_one({
            "playbook_key": "agent_search_cursor",
            "source": "Agent.md Rotating Maps Cursor",
            "sheet": "Rotation State",
            "rows": [["cursor", str(next_offset)], ["total_pairs", str(len(all_pairs))]],
            "imported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        return selected

    def discover_open_clients(self, pph_service: Any) -> dict[str, Any]:
        """Query keyless open feeds & US clinic directory without breaking SOURCE_CATALOG 16 parity."""
        warnings: list[str] = []
        open_proposals: list[ProjectListingDTO] = []
        open_leads: list[dict[str, Any]] = []
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat(timespec="seconds")
        cutoff = now_dt - timedelta(days=self._settings.pph_default_days)
        countries = pph_service.target_countries("both")

        # 1. Remotive public remote software jobs (strictly freelance/contract UK/US)
        try:
            raw_rem = self._request(self._settings.remotive_api_url, min(15, self._settings.network_timeout_seconds), max_attempts=1)
            for job in (json.loads(raw_rem).get("jobs") or [])[:40]:
                url = str(job.get("url") or "").strip()
                title = str(job.get("title") or "").strip()
                if not title or not is_safe_http_url(url):
                    continue
                jtype = str(job.get("job_type") or "").lower().replace("_", " ")
                raw_desc = str(job.get("description") or "")
                clean_desc = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", raw_desc)).strip()
                loc = str(job.get("candidate_required_location") or "")
                if FULL_TIME_TERMS.search(f"{jtype} {title} {clean_desc}"):
                    continue
                if "contract" not in jtype and "freelance" not in jtype and not re.search(r"\b(?:contract|freelance|consultant)\b", f"{title} {clean_desc}", re.IGNORECASE):
                    continue
                country = country_in_listing(f"{loc} {title} {clean_desc}")
                if not country:
                    continue
                try:
                    dto = ProjectListingDTO(
                        source="Remotive",
                        country=country,
                        city=loc,
                        title=title,
                        project_type="contract" if "contract" in jtype or "freelance" not in jtype else "freelance",
                        budget=str(job.get("salary") or ""),
                        posted_at=str(job.get("publication_date") or now_iso),
                        project_url=url,
                        description=clean_desc[:4000],
                    )
                except ValidationError:
                    continue
                if check_listing_eligibility(dto, countries, cutoff)[0]:
                    open_proposals.append(dto)
        except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"Remotive feed skipped ({type(exc).__name__}).")

        # 2. Arbeitnow public job board JSON (strictly freelance/contract UK/US)
        try:
            raw_arb = self._request(self._settings.arbeitnow_api_url, min(15, self._settings.network_timeout_seconds), max_attempts=1)
            for row in (json.loads(raw_arb).get("data") or [])[:50]:
                url = str(row.get("url") or "").strip()
                title = str(row.get("title") or "").strip()
                if not title or not is_safe_http_url(url):
                    continue
                jtypes = " ".join(str(x) for x in (row.get("job_types") or []))
                tags = " ".join(str(x) for x in (row.get("tags") or []))
                clean_desc = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", str(row.get("description") or ""))).strip()
                if FULL_TIME_TERMS.search(f"{title} {jtypes} {clean_desc}"):
                    continue
                if not re.search(r"\b(?:contract|freelance|consultant)\b", f"{title} {jtypes} {tags} {clean_desc}", re.IGNORECASE):
                    continue
                ts = row.get("created_at")
                posted_at = (
                    datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")
                    if isinstance(ts, (int, float))
                    else now_iso
                )
                loc = str(row.get("location") or "")
                country = country_in_listing(f"{loc} {title} {clean_desc}")
                if not country:
                    continue
                try:
                    dto = ProjectListingDTO(
                        source="Arbeitnow",
                        country=country,
                        city=loc,
                        title=title,
                        project_type="freelance",
                        posted_at=posted_at,
                        project_url=url,
                        description=clean_desc[:4000],
                    )
                except ValidationError:
                    continue
                if check_listing_eligibility(dto, countries, cutoff)[0]:
                    open_proposals.append(dto)
        except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"Arbeitnow feed skipped ({type(exc).__name__}).")

        # 3. Hacker News Algolia freelance/Ask-HN story leads
        try:
            raw_hn = self._request(self._settings.hn_algolia_url, min(12, self._settings.network_timeout_seconds), max_attempts=1)
            for idx, hit in enumerate((json.loads(raw_hn).get("hits") or [])[:15], 1):
                obj_id = str(hit.get("objectID") or "").strip()
                title = str(hit.get("title") or "").strip()
                if not obj_id or not title:
                    continue
                raw_url = str(hit.get("url") or "").strip() or f"https://news.ycombinator.com/item?id={obj_id}"
                safe_url = raw_url if is_safe_http_url(raw_url) else f"https://news.ycombinator.com/item?id={obj_id}"
                open_leads.append({
                    "lead_key": f"source_catalog_hn:{obj_id}",
                    "batch": "source_catalog_hn",
                    "segment": "Foreign / Startup Discovery",
                    "rank": idx,
                    "name": title[:120],
                    "location": "Remote / US",
                    "category": "Hacker News",
                    "channel": "Website / HN Thread",
                    "email": "",
                    "email_status": "Website Contact / HN Author",
                    "phone_or_social": str(hit.get("author") or ""),
                    "website_or_link": safe_url,
                    "problems": [title[:140]],
                    "message_ready": "N",
                    "email_subject": "",
                    "email_body": "",
                    "offer_anchor": "$35/hr or $350–700 trial",
                    "status": "Not Sent",
                    "next_step": "Review HN thread / founder site and send tailored intro",
                    "raw_source": "Hacker News Algolia",
                    "imported_at": now_iso,
                })
        except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"HN Algolia feed skipped ({type(exc).__name__}).")

        # 4. US CMS NPI Registry (open federal dental/clinic directory)
        try:
            raw_npi = self._request(self._settings.npi_registry_url, min(12, self._settings.network_timeout_seconds), max_attempts=1)
            for idx, rec in enumerate((json.loads(raw_npi).get("results") or [])[:15], 1):
                npi_num = str(rec.get("number") or "").strip()
                basic = rec.get("basic") or {}
                org_name = str(basic.get("organization_name") or "").strip()
                if not org_name:
                    org_name = " ".join(
                        str(basic.get(k) or "").strip() for k in ("first_name", "last_name")
                    ).strip()
                if not npi_num or not org_name:
                    continue
                locs = rec.get("addresses") or []
                loc_addr = next((a for a in locs if a.get("address_purpose") == "LOCATION"), locs[0] if locs else {})
                city_str = str(loc_addr.get("city") or "").title()
                state_str = str(loc_addr.get("state") or "")
                location_label = ", ".join(p for p in (city_str, state_str) if p) or "United States"
                taxonomies = rec.get("taxonomies") or []
                cat_desc = str((taxonomies[0] if taxonomies else {}).get("desc") or "Clinic / Dental")
                open_leads.append({
                    "lead_key": f"npi_clinic:{npi_num}",
                    "batch": "npi_us_clinics",
                    "segment": "US Dental & Clinic Directory",
                    "rank": idx,
                    "name": org_name,
                    "location": location_label,
                    "category": cat_desc,
                    "channel": "Phone / Clinic Website Lookup",
                    "email": "",
                    "email_status": "Phone Listed (Verify Website)",
                    "phone_or_social": str(loc_addr.get("telephone_number") or ""),
                    "website_or_link": f"https://npiregistry.cms.hhs.gov/provider-view/{npi_num}",
                    "problems": ["No standalone online booking URL listed in federal clinic directory"],
                    "message_ready": "N",
                    "email_subject": "",
                    "email_body": "",
                    "offer_anchor": "landing page in 5 days",
                    "status": "Not Sent",
                    "next_step": "Verify clinic website/email and send tailored booking demo",
                    "raw_source": "US CMS NPI Registry API",
                    "imported_at": now_iso,
                })
        except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"CMS NPI directory skipped ({type(exc).__name__}).")

        open_high = open_medium = open_skipped = open_proposals_saved = 0
        if open_proposals:
            open_high, open_medium, open_skipped = pph_service.persist_listings(
                open_proposals,
                self._settings.default_signature,
            )
            open_proposals_saved = len({p.project_url for p in open_proposals})

        open_leads_saved = 0
        if open_leads:
            stored_by_key = {
                str(d["lead_key"]): d
                for d in self._leads.list_leads(limit=1000)
                if d.get("lead_key")
            }
            merged_leads = [
                _merge_preserved_lead_fields(doc, stored_by_key.get(doc["lead_key"]))
                for doc in open_leads
            ]
            open_leads_saved = self._leads.upsert_many(merged_leads)

        return {
            "open_proposals_saved": open_proposals_saved,
            "open_high": open_high,
            "open_medium": open_medium,
            "open_skipped": open_skipped,
            "open_leads_saved": open_leads_saved,
            "warnings": warnings,
        }

    def run_unified_search(
        self,
        *,
        pph_service: Any,
        md_sync_service: Any,
        full_rotation: bool = False,
    ) -> dict[str, Any]:
        """Parameter-free GET /api/search: discover leads from all sources + MD + open client lists + rotating OSM, save to DB, and generate template emails."""
        all_res = pph_service.search_all_sources(
            country="both",
            days=self._settings.pph_default_days,
            signature=self._settings.default_signature,
            md_sync_fn=md_sync_service.sync_all,
        )

        open_res = self.discover_open_clients(pph_service)
        local_discovered = 0
        local_persisted = 0
        agent_runs: list[dict[str, Any]] = []
        warnings: list[str] = list(open_res["warnings"])

        for city, btype in self._select_city_category_pairs(full_rotation=full_rotation):
            run = self.run_agent_workflow(
                city=city,
                business_type=btype,
                service=self._settings.search_service,
                offer=self._settings.search_offer,
                proof="none yet",
                limit=self._settings.search_limit_per_city,
                writer_top_n=self._settings.search_limit_per_city,
                source_mode="auto",
                persist=True,
            )
            local_discovered += len(run["items"])
            local_persisted += run["persisted_to_db"]
            warnings.extend(run["warnings"])
            agent_runs.append({
                "city": city,
                "business_type": btype,
                "provider_used": run["provider_used"],
                "discovered": len(run["items"]),
                "saved": run["persisted_to_db"],
            })

        templates_generated = self.fill_missing_email_templates(
            offer=self._settings.search_offer,
            service=self._settings.search_service,
        )

        saved_leads = self._leads.list_leads(limit=500)
        emailable_ready = sum(
            1
            for doc in saved_leads
            if doc.get("status") == "Not Sent"
            and validate_recipient(str(doc.get("email") or ""), str(doc.get("email_status") or ""))[0]
            and str(doc.get("email_subject") or "").strip()
            and str(doc.get("email_body") or "").strip()
        )

        log_event(
            logger,
            "unified_search_completed",
            proposals_saved=all_res["scanned_eligible"] + open_res["open_proposals_saved"],
            local_discovered=local_discovered,
            open_leads_saved=open_res["open_leads_saved"],
            templates_generated=templates_generated,
            emailable_ready=emailable_ready,
        )
        return {
            "catalog_total": all_res["catalog_total"],
            "proposals_saved": all_res["scanned_eligible"] + open_res["open_proposals_saved"],
            "proposals_high": all_res["proposals_high"] + open_res["open_high"],
            "proposals_medium": all_res["proposals_medium"] + open_res["open_medium"],
            "proposals_skipped": all_res["proposals_skipped"] + open_res["open_skipped"],
            "manual_files_loaded": all_res["manual_files_loaded"],
            "local_leads_discovered": local_discovered,
            "total_leads_saved": int(all_res["manual_leads_imported"]) + int(open_res["open_leads_saved"]) + local_persisted,
            "templates_generated": templates_generated,
            "emailable_ready_count": emailable_ready,
            "sources": all_res["sources"],
            "agent_summary": {"runs": agent_runs, "open_directory_leads_saved": open_res["open_leads_saved"]},
            "leads": saved_leads,
            "proposals": pph_service.list_proposals(limit=100),
            "warnings": warnings,
        }
