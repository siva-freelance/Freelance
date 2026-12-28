"""Settings loader combining pyproject.toml ([tool.freelance_app]) and .env values."""

from dataclasses import dataclass, field
from functools import lru_cache
import os
from pathlib import Path
import re
import tomllib
import urllib.parse

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_PYPROJECT = ROOT_DIR / "pyproject.toml"
DEFAULT_ENV = ROOT_DIR / ".env"


def load_env_file(env_path: Path = DEFAULT_ENV) -> None:
    """Populate os.environ from a .env file without overriding existing shell variables."""
    if not env_path.exists():
        return
    for line_number, raw_line in enumerate(env_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(f"Invalid entry in {env_path.name} on line {line_number}.")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not key.replace("_", "").isalnum():
            raise ValueError(f"Invalid key in {env_path.name} on line {line_number}.")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            # Strip inline comments only when '#' is preceded by whitespace, preserving '#' inside passwords/URIs
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        os.environ.setdefault(key, value)


def load_toml_config(pyproject_path: Path = DEFAULT_PYPROJECT) -> dict:
    """Load [tool.freelance_app] and project metadata from pyproject.toml via tomllib."""
    if not pyproject_path.exists():
        return {}
    with pyproject_path.open("rb") as fh:
        parsed = tomllib.load(fh)
    project_meta = parsed.get("project", {})
    tool_cfg = parsed.get("tool", {}).get("freelance_app", {})
    return {"project": project_meta, "app": tool_cfg}


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings merging TOML configuration with .env values."""

    app_name: str
    app_version: str
    app_env: str
    app_host: str
    app_port: int
    mongo_uri: str = field(repr=False)
    mongo_db_name: str
    mongo_server_selection_timeout_ms: int
    mongo_socket_timeout_ms: int
    gmail_address: str
    gmail_app_password: str = field(repr=False)
    smtp_host: str
    smtp_port: int
    imap_host: str
    imap_port: int
    network_timeout_seconds: int
    default_signature: str
    smtp_send_delay_seconds: int
    pph_source_url: str
    twine_source_url: str
    pph_http_timeout_seconds: int
    pph_max_attempts: int
    pph_default_days: int
    pph_countries: tuple[str, ...]
    root_dir: Path
    wwr_source_url: str = "https://weworkremotely.com/categories/remote-programming-jobs.rss"
    wwr_fullstack_rss_url: str = "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss"
    yc_oss_source_url: str = "https://yc-oss.github.io/api/companies/all.json"
    overpass_api_url: str = "https://overpass-api.de/api/interpreter"
    photon_api_url: str = "https://photon.komoot.io/api"
    geoapify_places_url: str = "https://api.geoapify.com/v2/places"
    geoapify_api_key: str = field(default="", repr=False)
    trustmrr_base_url: str = "https://trustmrr.com/api/v1/startups"
    trustmrr_discovery_url: str = "https://trustmrr.com/api/ai/discovery"
    trustmrr_api_key: str = field(default="", repr=False)
    reddit_oauth_token: str = field(default="", repr=False)
    freelancer_oauth_token: str = field(default="", repr=False)
    producthunt_token: str = field(default="", repr=False)
    twilio_phone_number: str = ""
    leadgen_forward_to_phone: str = ""
    external_user_agent: str = "FreelanceOutreachMVC/0.1 (personal research tool)"
    search_cities: tuple[str, ...] = ("Chennai", "Bengaluru")
    search_business_types: tuple[str, ...] = ("clinics", "cafes")
    search_service: str = "Websites, AI automation, Software Development"
    search_offer: str = "landing page in 5 days, ₹8,000–15,000"
    search_limit_per_city: int = 10


def _build_mongo_uri(raw_uri: str, user: str, password: str) -> str:
    if not raw_uri:
        return ""
    if "://" not in raw_uri:
        raise ValueError("MONGO_STRING must include a URI scheme (mongodb:// or mongodb+srv://).")
    scheme, rest = raw_uri.split("://", 1)
    authority = rest.split("/", 1)[0]
    if "@" in authority or not user or not password:
        return raw_uri
    return f"{scheme}://{urllib.parse.quote_plus(user)}:{urllib.parse.quote_plus(password)}@{rest}"


@lru_cache(maxsize=1)
def get_settings(
    pyproject_path: Path = DEFAULT_PYPROJECT,
    env_path: Path = DEFAULT_ENV,
) -> Settings:
    """Return cached application settings built from pyproject.toml and .env."""
    load_env_file(env_path)
    toml_data = load_toml_config(pyproject_path)
    proj = toml_data.get("project", {})
    cfg = toml_data.get("app", {})

    raw_uri = os.environ.get("MONGO_STRING", "").strip()
    mongo_user = os.environ.get("MONGO_USER", "").strip()
    mongo_password = os.environ.get("MONGO_PASSWORD", "").strip()

    return Settings(
        app_name=str(cfg.get("title", proj.get("name", "Freelance Outreach & Lead Engine"))),
        app_version=str(proj.get("version", "0.1.0")),
        app_env=os.environ.get("APP_ENV", "development").strip(),
        app_host=os.environ.get("APP_HOST", "127.0.0.1").strip(),
        app_port=int(os.environ.get("APP_PORT", "8000")),
        mongo_uri=_build_mongo_uri(raw_uri, mongo_user, mongo_password),
        mongo_db_name=os.environ.get("MONGO_DB_NAME", str(cfg.get("mongo_db_name", "freelance_outreach"))).strip(),
        mongo_server_selection_timeout_ms=int(cfg.get("mongo_server_selection_timeout_ms", 10000)),
        mongo_socket_timeout_ms=int(cfg.get("mongo_socket_timeout_ms", 15000)),
        gmail_address=os.environ.get("GMAIL_ADDRESS", "").strip(),
        gmail_app_password=os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", ""),
        smtp_host=str(cfg.get("smtp_host", "smtp.gmail.com")),
        smtp_port=int(cfg.get("smtp_port", 465)),
        imap_host=str(cfg.get("imap_host", "imap.gmail.com")),
        imap_port=int(cfg.get("imap_port", 993)),
        network_timeout_seconds=int(cfg.get("network_timeout_seconds", 30)),
        default_signature=os.environ.get("OUTREACH_SIGNATURE", str(cfg.get("default_signature", "Siva"))).strip(),
        smtp_send_delay_seconds=int(os.environ.get("SMTP_SEND_DELAY_SECONDS", str(cfg.get("smtp_send_delay_seconds", 3)))),
        pph_source_url=str(cfg.get("pph_source_url", "https://www.peopleperhour.com/freelance-jobs/technology-programming")),
        twine_source_url=str(cfg.get("twine_source_url", "https://www.twine.net/jobs")),
        pph_http_timeout_seconds=int(cfg.get("pph_http_timeout_seconds", 20)),
        pph_max_attempts=int(cfg.get("pph_max_attempts", 3)),
        pph_default_days=int(cfg.get("pph_default_days", 30)),
        pph_countries=tuple(cfg.get("pph_countries", ["United Kingdom", "United States"])),
        root_dir=ROOT_DIR,
        wwr_source_url=str(cfg.get("wwr_source_url", "https://weworkremotely.com/categories/remote-programming-jobs.rss")),
        wwr_fullstack_rss_url=str(cfg.get("wwr_fullstack_rss_url", "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss")),
        yc_oss_source_url=str(cfg.get("yc_oss_source_url", "https://yc-oss.github.io/api/companies/all.json")),
        overpass_api_url=str(cfg.get("overpass_api_url", "https://overpass-api.de/api/interpreter")),
        photon_api_url=str(cfg.get("photon_api_url", "https://photon.komoot.io/api")),
        geoapify_places_url=str(cfg.get("geoapify_places_url", "https://api.geoapify.com/v2/places")),
        geoapify_api_key=os.environ.get("GEOAPIFY_API_KEY", "").strip(),
        trustmrr_base_url=str(cfg.get("trustmrr_base_url", "https://trustmrr.com/api/v1/startups")),
        trustmrr_discovery_url=str(cfg.get("trustmrr_discovery_url", "https://trustmrr.com/api/ai/discovery")),
        trustmrr_api_key=os.environ.get("TRUSTMRR_API_KEY", "").strip(),
        reddit_oauth_token=os.environ.get("REDDIT_OAUTH_TOKEN", "").strip(),
        freelancer_oauth_token=os.environ.get("FREELANCER_OAUTH_TOKEN", "").strip(),
        producthunt_token=os.environ.get("PRODUCTHUNT_TOKEN", "").strip(),
        twilio_phone_number=os.environ.get("TWILIO_PHONE_NUMBER", "").strip(),
        leadgen_forward_to_phone=os.environ.get("LEADGEN_FORWARD_TO_PHONE", "").strip(),
        external_user_agent=str(cfg.get("external_user_agent", "FreelanceOutreachMVC/0.1 (personal research tool)")),
        search_cities=tuple(cfg.get("search_cities", ["Chennai", "Bengaluru"])),
        search_business_types=tuple(cfg.get("search_business_types", ["clinics", "cafes"])),
        search_service=str(cfg.get("search_service", "Websites, AI automation, Software Development")),
        search_offer=str(cfg.get("search_offer", "landing page in 5 days, ₹8,000–15,000")),
        search_limit_per_city=int(cfg.get("search_limit_per_city", 10)),
    )
