"""Card-free business discovery (OSM Overpass + Photon + optional Geoapify), email extraction, Agent.md writer, and unified GET /api/search runner."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import contextvars
from datetime import datetime, timezone
import http.client
import json
import logging
import re
from typing import Any, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from app.config.settings import Settings
from app.models.dtos import is_safe_http_url
from app.models.repositories import LeadRepository, PlaybookRepository
from app.services.correlation import log_event
from app.services.http_client import HostCooldownTracker, safe_http_request
from app.services.outreach_service import validate_recipient

logger = logging.getLogger("freelance_mvc")

OSM_CATEGORY_TAGS: dict[str, list[tuple[str, str]]] = {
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
    """Extract first valid public contact email from mailto links or visible contact snippets."""
    candidates = re.findall(r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", raw_text, re.IGNORECASE)
    for addr in candidates:
        low = addr.strip().lower()
        domain = low.split("@", 1)[-1]
        if domain in PLACEHOLDER_EMAIL_DOMAINS or domain.endswith((".png", ".jpg", ".svg")):
            continue
        ok, _ = validate_recipient(low)
        if ok:
            return low
    return ""


def _clamp_under_80_words(body: str) -> str:
    words = body.split()
    if len(words) < 80:
        return body
    trimmed = " ".join(words[:70]).rstrip(",;:-.")
    return f"{trimmed}. Open to seeing a quick demo?"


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
                    out.append({
                        "rank": idx,
                        "name": name,
                        "category": business_type,
                        "city": city,
                        "resolved_location": str(props.get("formatted") or resolved_label),
                        "website_url": safe_web,
                        "website_or_link": safe_web or f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}",
                        "phone": str(contact.get("phone") or ""),
                        "email": valid_email,
                        "source": "Geoapify Places (OSM)",
                    })
                return out[:limit], "geoapify", warnings
            except (HTTPError, URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
                warnings.append(f"Geoapify fallback to Overpass ({type(exc).__name__}).")

        clauses = "\n".join(
            f'  nwr["{k}"="{v}"]["name"](around:10000,{lat:.5f},{lon:.5f});'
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
            phone = str(tags.get("phone") or tags.get("contact:phone") or "")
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

    def audit_website(
        self,
        website_url: str,
        *,
        existing_email: str = "",
    ) -> tuple[Literal["verified", "unverified", "no_website"], list[str], int, str]:
        """Inspect reachable website cleanly (SSRF-safe + email extraction); mark failed fetches UNVERIFIED."""
        if not website_url:
            return (
                "no_website",
                [
                    "No standalone website listed (customers cannot browse services or book online)",
                    "Missing direct booking / lead form captured from search",
                ],
                95,
                existing_email,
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
        ease_score = 72 + min(len(problems) * 6, 20)
        return "verified", problems[:2], ease_score, found_email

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

        body = _clamp_under_80_words(body)
        return subject, body, len(body.split())

    def fill_missing_email_templates(
        self,
        *,
        offer: str,
        service: str,
    ) -> int:
        """Generate tailored template emails in MongoDB for any Not Sent leads lacking a subject/body."""
        pending_leads = self._leads.list_leads(status="Not Sent", limit=300)
        updates: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

        for idx, doc in enumerate(pending_leads):
            has_subj = isinstance(doc.get("email_subject"), str) and bool(doc["email_subject"].strip())
            has_body = isinstance(doc.get("email_body"), str) and bool(doc["email_body"].strip())
            if has_subj and has_body:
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
        audit_results: dict[int, tuple[Literal["verified", "unverified", "no_website"], list[str], int, str]] = {}
        if source_mode == "db_only":
            for i, b in enumerate(subset):
                audit_results[i] = (
                    "no_website" if not b.get("website_url") else "unverified",
                    ["Not live-checked in db_only mode — UNVERIFIED"] if b.get("website_url") else ["No website listed"],
                    75 if b.get("website_url") else 95,
                    str(b.get("email") or ""),
                )
        else:
            with ThreadPoolExecutor(max_workers=5) as pool:
                futs = {
                    pool.submit(
                        contextvars.copy_context().run,
                        self.audit_website,
                        b.get("website_url", ""),
                        existing_email=str(b.get("email") or ""),
                    ): i
                    for i, b in enumerate(subset)
                }
                for fut in as_completed(futs):
                    idx_key = futs[fut]
                    audit_results[idx_key] = fut.result()

        audited: list[dict[str, Any]] = []
        batch_slug = f"agent_{_slugify(city)}_{_slugify(business_type)}"
        for i, biz in enumerate(subset):
            v_status, problems, ease, resolved_email = audit_results[i]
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
                "phone_or_social": biz.get("phone") or "",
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
                prev = stored_by_key.get(item["lead_key"]) or {}
                prev_email = str(prev.get("email") or "").strip()
                email_addr = item["email"] or prev_email
                email_status = (
                    "Email Found (Website/OSM)"
                    if item["email"]
                    else (str(prev.get("email_status") or "Email Found") if prev_email else "No Public Email Found")
                )
                keep_prev_template = bool(
                    prev
                    and (
                        prev.get("status", "Not Sent") != "Not Sent"
                        or (isinstance(prev.get("email_body"), str) and prev["email_body"].strip())
                    )
                )
                eff_subj = str(prev.get("email_subject") or "") if keep_prev_template else subj
                eff_body = str(prev.get("email_body") or "") if keep_prev_template else body
                eff_ready = str(prev.get("message_ready") or ("Y" if eff_body else "N")) if keep_prev_template else ready
                docs_to_persist.append({
                    "lead_key": item["lead_key"],
                    "batch": batch_slug,
                    "segment": f"Agent.md Local SMB ({city})",
                    "rank": ordinal,
                    "name": item["name"],
                    "location": city,
                    "category": item["category"],
                    "channel": "Email" if email_addr else "Phone / Website",
                    "email": email_addr,
                    "email_status": email_status,
                    "phone_or_social": item["phone_or_social"] or str(prev.get("phone_or_social") or ""),
                    "website_or_link": item["website_or_link"],
                    "problems": item["problems"],
                    "message_ready": eff_ready,
                    "email_subject": eff_subj,
                    "email_body": eff_body,
                    "offer_anchor": offer,
                    "status": "Not Sent",
                    "next_step": next_step,
                    "raw_source": f"GET /api/search ({item['source']})",
                    "imported_at": now_iso,
                })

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

    def run_unified_search(
        self,
        *,
        pph_service: Any,
        md_sync_service: Any,
    ) -> dict[str, Any]:
        """Parameter-free GET /api/search: discover leads from all sources + MD + local OSM, save to DB, and generate template emails."""
        all_res = pph_service.search_all_sources(
            country="both",
            days=self._settings.pph_default_days,
            signature=self._settings.default_signature,
            md_sync_fn=md_sync_service.sync_all,
        )

        local_discovered = 0
        local_persisted = 0
        agent_runs: list[dict[str, Any]] = []
        warnings: list[str] = []

        cities = list(self._settings.search_cities) or ["Chennai", "Bengaluru"]
        btypes = list(self._settings.search_business_types) or ["clinics"]
        for city in cities:
            for btype in btypes:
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

        saved_leads = self._leads.list_leads(limit=300)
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
            proposals_saved=all_res["scanned_eligible"],
            local_discovered=local_discovered,
            templates_generated=templates_generated,
            emailable_ready=emailable_ready,
        )
        return {
            "catalog_total": all_res["catalog_total"],
            "proposals_saved": all_res["scanned_eligible"],
            "proposals_high": all_res["proposals_high"],
            "proposals_medium": all_res["proposals_medium"],
            "proposals_skipped": all_res["proposals_skipped"],
            "manual_files_loaded": all_res["manual_files_loaded"],
            "local_leads_discovered": local_discovered,
            "total_leads_saved": int(all_res["manual_leads_imported"]) + local_persisted,
            "templates_generated": templates_generated,
            "emailable_ready_count": emailable_ready,
            "sources": all_res["sources"],
            "agent_summary": {"runs": agent_runs},
            "leads": saved_leads,
            "proposals": all_res["proposals"],
            "warnings": warnings,
        }
