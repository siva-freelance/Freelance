"""Find recent UK/US freelance software projects on PeoplePerHour.

Run once or add --watch to repeat scans until Ctrl+C. Results require manual review.
"""

import argparse
import csv
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from json import JSONDecoder
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


SOURCE_URL = "https://www.peopleperhour.com/freelance-jobs/technology-programming"
TWINE_URL = "https://www.twine.net/jobs"
STATE_MARKER = "window.PPHReact.initialState="
HTTP_TIMEOUT = 20
MAX_ATTEMPTS = 3
COUNTRIES = {
    "uk": "United Kingdom",
    "us": "United States",
}
FULL_TIME_TERMS = re.compile(
    r"\b(?:full[\s-]?time|permanent|salary|salaried|employee|employment|"
    r"w-?2|visa sponsorship|internship)\b",
    re.IGNORECASE,
)
SOURCE_CATALOG = (
    ("PeoplePerHour", SOURCE_URL, "automatic"),
    ("Twine", TWINE_URL, "automatic"),
    ("Fiverr", "https://www.fiverr.com/categories/programming-tech", "manual CSV; client briefs require your seller account"),
    ("Upwork", "https://www.upwork.com/nx/search/jobs/", "manual CSV; public page may require account filters"),
    ("Contra", "https://contra.com/opportunities", "manual CSV/account"),
    ("Hubstaff Talent", "https://hubstafftalent.net", "manual review; browse-jobs link needs checking"),
    ("Guru", "https://www.guru.com/d/jobs/", "manual CSV; listing access may be restricted"),
    ("Freelancer.com", "https://www.freelancer.com/jobs/", "manual CSV; country/date not reliable in listing"),
    ("Indie Hackers", "https://www.indiehackers.com/", "manual founder discovery; not a job board"),
    ("Reddit r/forhire", "https://www.reddit.com/r/forhire/", "manual review; public feed unavailable"),
    ("Workana", "https://www.workana.com/jobs?category=it-programming", "manual CSV/account"),
    ("We Work Remotely", "https://weworkremotely.com/categories/remote-full-stack-programming-jobs", "manual review; mixed employment and contract posts"),
    ("Product Hunt", "https://www.producthunt.com/", "manual founder discovery"),
    ("Y Combinator companies", "https://www.ycombinator.com/companies", "manual founder discovery"),
    ("LinkedIn Services", "https://www.linkedin.com/services/", "manual client discovery/account"),
    ("Crunchbase", "https://www.crunchbase.com/discover/organization.companies", "manual company discovery; access may be restricted"),
)
CSV_FIELDS = (
    "source",
    "country",
    "city",
    "title",
    "project_type",
    "budget",
    "posted_at",
    "proposal_count",
    "project_url",
    "description",
)


def fetch_page():
    return fetch_url(SOURCE_URL)


def fetch_url(url):
    request = Request(
        url,
        headers={
            "Accept": "text/html",
            "User-Agent": "FreelanceProjectFinder/1.0 (personal project research)",
        },
    )
    for attempt in range(MAX_ATTEMPTS):
        try:
            with urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return response.read().decode("utf-8", errors="replace")
        except HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code < 600
            if not retryable or attempt == MAX_ATTEMPTS - 1:
                raise
        except URLError:
            if attempt == MAX_ATTEMPTS - 1:
                raise
        time.sleep(2**attempt)
    raise RuntimeError("PeoplePerHour could not be reached after retries.")


def load_projects(page_html):
    marker_position = page_html.find(STATE_MARKER)
    if marker_position < 0:
        raise ValueError("PeoplePerHour page no longer contains its project data.")

    json_start = marker_position + len(STATE_MARKER)
    state, _ = JSONDecoder().raw_decode(page_html[json_start:])
    projects = state.get("entities", {}).get("projects")
    if not isinstance(projects, dict):
        raise ValueError("PeoplePerHour returned an unexpected project data format.")

    return [
        record["attributes"]
        for record in projects.values()
        if isinstance(record, dict) and isinstance(record.get("attributes"), dict)
    ]


def parse_posted_at(value):
    if not isinstance(value, str):
        return None
    try:
        posted_at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    return posted_at


def normalize_country(value):
    text = (value or "").strip().lower()
    if text in {"uk", "u.k.", "united kingdom", "great britain", "england", "scotland", "wales", "northern ireland"}:
        return COUNTRIES["uk"]
    if text in {"us", "u.s.", "usa", "u.s.a.", "united states", "united states of america"}:
        return COUNTRIES["us"]
    return value.strip() if isinstance(value, str) else ""


def listing_is_eligible(country, title, description, project_type, is_open, posted_at, countries, cutoff):
    if normalize_country(country) not in countries or not is_open:
        return False
    if project_type not in {"fixed_price", "hourly", "contract", "freelance", "project"}:
        return False
    if FULL_TIME_TERMS.search("{} {}".format(title or "", description or "")):
        return False
    posted = parse_posted_at(posted_at)
    return posted is not None and posted >= cutoff


def is_eligible(project, countries, cutoff):
    client = project.get("client")
    if not isinstance(client, dict) or project.get("item_type") != "job":
        return False
    return listing_is_eligible(
        client.get("country"),
        project.get("title"),
        project.get("proj_desc"),
        project.get("project_type"),
        project.get("open") is True,
        project.get("posted_dt"),
        countries,
        cutoff,
    )


def make_lead(project, source="PeoplePerHour"):
    client = project["client"]
    description = re.sub(r"<[^>]*>", " ", project.get("proj_desc") or "")
    description = re.sub(r"\s+", " ", description).strip()
    budget = project.get("budget")
    currency = project.get("currency")
    budget_text = "{} {}".format(currency, budget) if budget is not None else ""

    return {
        "source": source,
        "country": client.get("country", ""),
        "city": client.get("city", ""),
        "title": project.get("title", ""),
        "project_type": project.get("project_type", ""),
        "budget": budget_text,
        "posted_at": project.get("posted_dt", ""),
        "proposal_count": project.get("proposalCount", ""),
        "project_url": project.get("url", ""),
        "description": description,
    }


class ListingCardParser(HTMLParser):
    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.cards = []
        self.card = None
        self.depth = 0
        self.anchor_text = None

    def handle_starttag(self, tag, raw_attributes):
        attributes = dict(raw_attributes)
        if self.card is None:
            is_twine_card = tag == "article" and attributes.get("data-job-id")
            if not is_twine_card:
                return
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
        href = attributes.get("href", "")
        if tag == "a" and href:
            self.card["links"].append(href)
            self.anchor_text = []

    def handle_data(self, data):
        if self.card is None:
            return
        text = data.strip()
        if text:
            self.card["text"].append(text)
            if self.anchor_text is not None:
                self.anchor_text.append(text)

    def handle_endtag(self, tag):
        if self.card is None:
            return
        if tag == "a" and self.anchor_text is not None:
            anchor_text = " ".join(self.anchor_text).strip()
            if anchor_text.lower() not in {
                "external",
                "read more",
                "view job",
                "view on site",
                "apply",
                "apply now",
                "easy apply",
            } and not self.card["title"]:
                self.card["title"] = anchor_text
            self.anchor_text = None
        if tag not in self.VOID_TAGS:
            self.depth -= 1
            if self.depth == 0:
                self.cards.append(self.card)
                self.card = None


def country_in_listing(text):
    if re.search(r"\b(?:United Kingdom|Great Britain|UK|U\.K\.)\b", text, re.IGNORECASE):
        return COUNTRIES["uk"]
    if re.search(
        r"\b(?:United States(?: of America)?|USA|U\.S\.A\.|US[- ]based|U\.S\.-based)\b",
        text,
        re.IGNORECASE,
    ):
        return COUNTRIES["us"]
    return ""


def relative_posted_at(text):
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
        amount, unit = age.split()[:2]
        amount = int(amount)
        if unit.startswith("hour"):
            delta = timedelta(hours=amount)
        elif unit.startswith("day"):
            delta = timedelta(days=amount)
        elif unit.startswith("week"):
            delta = timedelta(weeks=amount)
        else:
            delta = timedelta(days=30 * amount)
    return (datetime.now(timezone.utc) - delta).replace(microsecond=0).isoformat()


def parse_twine_listings(page_html, countries, cutoff):
    parser = ListingCardParser()
    parser.feed(page_html)
    if not parser.cards:
        raise ValueError("Twine page no longer contains recognizable job cards.")

    leads = []
    for card in parser.cards:
        text = " ".join(card["text"])
        if not card["title"] or not card["links"]:
            continue
        url = urljoin(TWINE_URL, card["links"][0])
        country = country_in_listing("{} {}".format(text, url))
        posted_at = relative_posted_at(text)
        if not country or not posted_at:
            continue
        if not re.search(
            r"\b(?:contract|freelance|day rate|fixed[- ]price|hourly)\b",
            text,
            re.IGNORECASE,
        ):
            continue
        project_type = "contract"
        if not listing_is_eligible(
            country,
            card["title"],
            text,
            project_type,
            True,
            posted_at,
            countries,
            cutoff,
        ):
            continue

        budget_match = re.search(
            r"[$£€]\s?[\d,]+(?:\s*[–-]\s*[$£€]?\s?[\d,]+)?",
            text,
        )
        leads.append(
            {
                "source": "Twine",
                "country": country,
                "city": "",
                "title": card["title"],
                "project_type": project_type,
                "budget": budget_match.group(0) if budget_match else "",
                "posted_at": posted_at,
                "proposal_count": "",
                "project_url": url,
                "description": text[:4000],
            }
        )
    return leads


def load_manual_csv(path, default_source, countries, cutoff):
    required_fields = {
        "country",
        "title",
        "project_type",
        "posted_at",
        "project_url",
        "description",
    }
    leads = []
    with path.open("r", encoding="utf-8-sig", newline="") as input_file:
        reader = csv.DictReader(input_file)
        missing_fields = required_fields - set(reader.fieldnames or ())
        if missing_fields:
            raise ValueError(
                "Manual CSV is missing required columns: {}".format(
                    ", ".join(sorted(missing_fields))
                )
            )
        for row_number, row in enumerate(reader, 2):
            country = normalize_country(row.get("country"))
            project_type = (row.get("project_type") or "").strip().lower().replace("-", "_").replace(" ", "_")
            status = (row.get("status") or "open").strip().lower()
            project_url = (row.get("project_url") or "").strip()
            if not project_url:
                raise ValueError(
                    "Manual CSV row {} has no project_url.".format(row_number)
                )
            if not listing_is_eligible(
                country,
                row.get("title"),
                row.get("description"),
                project_type,
                status not in {"closed", "expired", "filled", "inactive"},
                row.get("posted_at"),
                countries,
                cutoff,
            ):
                continue
            leads.append(
                {
                    "source": (row.get("source") or "").strip() or default_source,
                    "country": country,
                    "city": (row.get("city") or "").strip(),
                    "title": (row.get("title") or "").strip(),
                    "project_type": project_type,
                    "budget": (row.get("budget") or "").strip(),
                    "posted_at": (row.get("posted_at") or "").strip(),
                    "proposal_count": (row.get("proposal_count") or "").strip(),
                    "project_url": project_url,
                    "description": (row.get("description") or "").strip(),
                }
            )
    return leads


def write_csv(path, leads):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(leads)


def save_leads(database_path, leads):
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    try:
        with connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS freelance_projects (
                    project_url TEXT PRIMARY KEY,
                    source TEXT NOT NULL DEFAULT 'PeoplePerHour',
                    country TEXT NOT NULL,
                    city TEXT NOT NULL,
                    title TEXT NOT NULL,
                    project_type TEXT NOT NULL,
                    budget TEXT NOT NULL,
                    posted_at TEXT NOT NULL,
                    proposal_count TEXT NOT NULL,
                    description TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(freelance_projects)")
            }
            if "source" not in columns:
                connection.execute(
                    """
                    ALTER TABLE freelance_projects
                    ADD COLUMN source TEXT NOT NULL DEFAULT 'PeoplePerHour'
                    """
                )
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            connection.executemany(
                """
                INSERT INTO freelance_projects (
                    project_url, source, country, city, title, project_type, budget,
                    posted_at, proposal_count, description, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_url) DO UPDATE SET
                    source = excluded.source,
                    country = excluded.country,
                    city = excluded.city,
                    title = excluded.title,
                    project_type = excluded.project_type,
                    budget = excluded.budget,
                    posted_at = excluded.posted_at,
                    proposal_count = excluded.proposal_count,
                    description = excluded.description,
                    last_seen_at = excluded.last_seen_at
                """,
                [
                    (
                        lead["project_url"],
                        lead.get("source", "PeoplePerHour"),
                        lead["country"],
                        lead["city"],
                        lead["title"],
                        lead["project_type"],
                        lead["budget"],
                        lead["posted_at"],
                        str(lead["proposal_count"]),
                        lead["description"],
                        now,
                        now,
                    )
                    for lead in leads
                ],
            )
    finally:
        connection.close()


def run_scan(selected_countries, days, output_path, database_path, scan_source):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    sources = (
        ("peopleperhour", "PeoplePerHour"),
        ("twine", "Twine"),
    )
    if scan_source != "all":
        sources = tuple(source for source in sources if source[0] == scan_source)

    leads = []
    successful_sources = 0
    for source_id, source_name in sources:
        try:
            page_html = fetch_page() if source_id == "peopleperhour" else fetch_url(TWINE_URL)
            if source_id == "peopleperhour":
                projects = load_projects(page_html)
                source_leads = [
                    make_lead(project, source_name)
                    for project in projects
                    if is_eligible(project, selected_countries, cutoff)
                ]
            else:
                source_leads = parse_twine_listings(
                    page_html,
                    selected_countries,
                    cutoff,
                )
            successful_sources += 1
            leads.extend(source_leads)
        except (HTTPError, URLError, OSError, ValueError, RuntimeError) as error:
            print(
                "Error scanning {}: {}".format(source_name, error),
                file=sys.stderr,
            )

    if not successful_sources:
        print("No sources could be scanned successfully.", file=sys.stderr)
        return 1

    leads_by_url = {lead["project_url"]: lead for lead in leads if lead["project_url"]}
    leads = list(leads_by_url.values())
    try:
        save_leads(database_path, leads)
        write_csv(output_path, leads)
    except (OSError, sqlite3.Error, ValueError) as error:
        print("Error:", error, file=sys.stderr)
        return 1

    uk_count = sum(lead["country"] == COUNTRIES["uk"] for lead in leads)
    us_count = sum(lead["country"] == COUNTRIES["us"] for lead in leads)
    print(
        "Found {} matching freelance projects (UK: {}, US: {}).".format(
            len(leads), uk_count, us_count
        )
    )
    print("Saved/updated {} records in: {}".format(len(leads), database_path.resolve()))
    print("Saved review list to:", output_path.resolve())
    print("Check each project is still open and suitable before contacting the client.")
    return 0


def run_import(path, source, selected_countries, days, output_path, database_path):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        leads = load_manual_csv(path, source, selected_countries, cutoff)
        save_leads(database_path, leads)
        write_csv(output_path, leads)
    except (OSError, sqlite3.Error, ValueError) as error:
        print("Error importing CSV:", error, file=sys.stderr)
        return 1

    print("Imported {} matching rows from {}.".format(len(leads), path))
    print("Saved/updated records in:", database_path.resolve())
    print("Saved review list to:", output_path.resolve())
    return 0


def list_sources():
    print("Automatic listing scans:")
    print("  PeoplePerHour — {}".format(SOURCE_URL))
    print("  Twine — {}".format(TWINE_URL))
    print("Manual discovery or CSV import:")
    for name, url, method in SOURCE_CATALOG[2:]:
        print("  {} — {} ({})".format(name, url, method))
    print(
        "Use --import-csv with columns: source,country,city,title,project_type,"
        "budget,posted_at,proposal_count,project_url,description,status"
    )


def run_watch(selected_countries, days, output_path, database_path, scan_source, interval_minutes):
    try:
        while True:
            run_scan(
                selected_countries,
                days,
                output_path,
                database_path,
                scan_source,
            )
            print(
                "Next scan in {} minute(s). Press Ctrl+C to stop.".format(
                    interval_minutes
                )
            )
            time.sleep(interval_minutes * 60)
    except KeyboardInterrupt:
        print("\nSearch stopped.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Find recent UK/US freelance software project requests, excluding FTE signals."
    )
    parser.add_argument(
        "--country",
        choices=("uk", "us", "both"),
        default="both",
        help="Client profile location to include (default: both)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Only include projects posted within this many days (default: 30)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="CSV output path (default: freelance_clients_YYYY-MM-DD.csv beside this script)",
    )
    parser.add_argument(
        "--source",
        choices=("all", "peopleperhour", "twine"),
        default="all",
        help="Public source(s) to scan automatically (default: all)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(__file__).with_name("freelance_clients.sqlite3"),
        help="SQLite database path (default: freelance_clients.sqlite3 beside this script)",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Repeat scans until stopped with Ctrl+C",
    )
    parser.add_argument(
        "--list-sources",
        action="store_true",
        help="Print automatic and manual source URLs",
    )
    parser.add_argument(
        "--import-csv",
        type=Path,
        help="Import a manually prepared source CSV into the database",
    )
    parser.add_argument(
        "--import-source",
        default="Fiverr",
        help="Source label for imported rows without a source column (default: Fiverr)",
    )
    parser.add_argument(
        "--interval-minutes",
        type=int,
        default=30,
        help="Minutes between scans in watch mode (default: 30)",
    )
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")
    if args.interval_minutes < 1:
        parser.error("--interval-minutes must be at least 1")
    if args.list_sources:
        if args.import_csv:
            parser.error("--list-sources and --import-csv cannot be used together")
        list_sources()
        return 0
    if args.import_csv and args.watch:
        parser.error("--import-csv cannot be combined with --watch")

    selected_countries = (
        set(COUNTRIES.values())
        if args.country == "both"
        else {COUNTRIES[args.country]}
    )
    output_path = args.output or Path(__file__).with_name(
        "freelance_clients_{}.csv".format(datetime.now().date().isoformat())
    )

    if args.import_csv:
        return run_import(
            args.import_csv,
            args.import_source,
            selected_countries,
            args.days,
            output_path,
            args.db,
        )
    if args.watch:
        return run_watch(
            selected_countries,
            args.days,
            output_path,
            args.db,
            args.source,
            args.interval_minutes,
        )
    return run_scan(selected_countries, args.days, output_path, args.db, args.source)


if __name__ == "__main__":
    sys.exit(main())
