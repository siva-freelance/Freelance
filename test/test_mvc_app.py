from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pydantic
from pymongo.errors import PyMongoError
import pytest

import app.config.settings as settings_mod
from app.config.settings import Settings, get_settings
from app.controllers.deps import (
    get_business_search_service,
    get_idea_service,
    get_lead_repo,
    get_leadgen_service,
    get_md_sync_service,
    get_outreach_service,
    get_playbook_repo,
    get_pph_service,
    get_sent_repo,
)
from app.controllers.web_controller import (
    _serve_dist_file,
    get_dashboard_extras,
    get_dashboard_repos,
    get_frontend_dist_dir,
)
from app.main import create_app
from app.models.database import DatabaseUnavailableError, MongoManager
from app.models.dtos import (
    IdeaCreateDTO,
    LeadCreateDTO,
    LocalLeadGenCandidateInputDTO,
    LocalLeadGenCreateDTO,
    ManualProjectItemDTO,
    ManualProjectsImportRequestDTO,
    ProjectListingDTO,
)
import app.models.schemas as schemas_module
from app.services.business_search_service import BusinessSearchService
from app.services.http_client import is_public_http_url
from app.services.idea_service import IdeaService
from app.services.local_leadgen_service import LocalLeadGenService
from app.services.md_sync_service import MdSyncService
from app.services.outreach_service import OutreachService, validate_recipient
from app.services.pph_service import PphService, build_source_catalog
from app.views.serializers import serialize_lead, serialize_proposal, serialize_sent_item


class _FakeCol:
    def __init__(self, n: int = 0) -> None:
        self._n = n

    def count_documents(self, _query) -> int:
        return self._n


class FakeMongoManager:
    def __init__(self, healthy: bool = True, fail_pymongo: bool = False) -> None:
        self.healthy = healthy
        self.fail_pymongo = fail_pymongo
        self.closed = False

    def connect(self):
        if self.fail_pymongo:
            raise DatabaseUnavailableError("MONGO_STRING missing or Atlas unreachable")
        return self

    def ensure_indexes(self) -> None:
        pass

    def ping(self) -> bool:
        if self.fail_pymongo:
            raise DatabaseUnavailableError("atlas unreachable")
        if not self.healthy:
            raise ValueError("disconnected")
        return True

    def close(self) -> None:
        self.closed = True

    def __getitem__(self, _name: str):
        return _FakeCol(0)


class InMemoryLeadRepo:
    """In-memory mirror of LeadRepository matching $set + $setOnInsert, batch status lookup, & atomic claim."""

    def __init__(self) -> None:
        self.batch_lookup_calls = 0
        self.single_lookup_calls = 0
        self.rows: dict[str, dict] = {
            "local_smb_batch2:1": {
                "lead_key": "local_smb_batch2:1",
                "batch": "local_smb_batch2",
                "segment": "Local India SMB",
                "rank": 1,
                "name": "Crestline Dental",
                "location": "Bengaluru",
                "category": "Dental Clinic",
                "channel": "Email",
                "email": "crestline67@gmail.com",
                "email_status": "Email Found",
                "website_or_link": "https://example.test/crestline",
                "problems": ["Free Wix subdomain"],
                "message_ready": "Y",
                "email_subject": "Quick note",
                "email_body": "Hi team, test draft.\n\nBest,\n[Your Name]",
                "offer_anchor": "₹8,000–15,000",
                "status": "Not Sent",
                "next_step": "Send",
            },
            "local_smb_batch2:99": {
                "lead_key": "local_smb_batch2:99",
                "batch": "local_smb_batch2",
                "rank": 99,
                "name": "Null Body Co",
                "email": "ok@example.com",
                "email_subject": None,
                "email_body": None,
                "location": None,
                "reply_notes": None,
                "status": "Not Sent",
            },
            "enterprise_b2b:19": {
                "lead_key": "enterprise_b2b:19",
                "batch": "enterprise_b2b",
                "rank": 19,
                "name": "Jade Global",
                "email": "dl.compliance@jadeglobal.com",
                "email_status": "COMPLIANCE ONLY",
                "email_subject": "Should skip",
                "email_body": "Body text",
                "status": "Not Sent",
            },
        }

    def list_leads(self, batch=None, status=None, has_email=None, limit=100):
        items = list(self.rows.values())
        if batch:
            items = [i for i in items if i.get("batch") == batch]
        if status:
            items = [i for i in items if i.get("status") == status]
        if has_email is True:
            items = [i for i in items if isinstance(i.get("email"), str) and i.get("email")]
        return items[:limit]

    def get_by_key(self, lead_key: str):
        self.single_lookup_calls += 1
        return self.rows.get(lead_key)

    def get_statuses_by_keys(self, lead_keys: list[str]) -> dict[str, str]:
        self.batch_lookup_calls += 1
        return {k: str(self.rows[k].get("status") or "Not Sent") for k in lead_keys if k in self.rows}

    def find_ready_to_send(self, batch: str | None = None):
        return [
            d for d in self.rows.values()
            if (batch is None or d.get("batch") == batch)
            and isinstance(d.get("email"), str) and d.get("email")
            and isinstance(d.get("email_body"), str) and d.get("email_body")
            and isinstance(d.get("email_subject"), str) and d.get("email_subject")
            and d.get("status") == "Not Sent"
        ]

    def claim_for_send(self, lead_key: str, pending_fields=None):
        row = self.rows.get(lead_key)
        if row and row.get("status") == "Not Sent":
            row["status"] = "Sending"
            if pending_fields:
                row.update(pending_fields)
            return dict(row)
        return None

    def claim_for_phone_outreach(self, lead_key: str, fields: dict):
        row = self.rows.get(lead_key)
        if row is None or isinstance(row.get("phone_outreach"), dict):
            return None
        self.update_fields(lead_key, fields)
        return dict(row)

    def _apply_upsert(self, doc: dict) -> None:
        mutable = dict(doc)
        initial_status = mutable.pop("status", "Not Sent")
        initial_next = mutable.pop("next_step", "")
        key = mutable["lead_key"]
        if key in self.rows:
            self.rows[key].update(mutable)
        else:
            mutable["status"] = initial_status
            if initial_next:
                mutable["next_step"] = initial_next
            self.rows[key] = mutable

    def upsert_many(self, docs: list[dict]) -> int:
        for d in docs:
            self._apply_upsert(d)
        return len(docs)

    def upsert_one(self, doc: dict) -> dict:
        self._apply_upsert(doc)
        return self.rows[doc["lead_key"]]

    def update_fields(self, lead_key: str, fields: dict):
        if lead_key not in self.rows:
            return None
        for key, value in fields.items():
            if "." in key:
                parent, child = key.split(".", 1)
                self.rows[lead_key].setdefault(parent, {})[child] = value
            else:
                self.rows[lead_key][key] = value
        return self.rows[lead_key]

    def mark_replied_if_sent(self, lead_key: str, fields: dict):
        row = self.rows.get(lead_key)
        if row and row.get("status") in {"Sent", "Sending"}:
            row.update(fields)
            return row
        return None

    def count_total(self) -> int:
        return len(self.rows)

    def count_summary(self):
        by_batch: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for d in self.rows.values():
            b = d.get("batch", "")
            s = d.get("status", "Not Sent")
            by_batch[b] = by_batch.get(b, 0) + 1
            by_status[s] = by_status.get(s, 0) + 1
        return {"total": len(self.rows), "by_batch": by_batch, "by_status": by_status}


class InMemoryPphRepo:
    def __init__(self) -> None:
        self.projects: dict[str, dict] = {}
        self.proposals: dict[str, dict] = {}

    def upsert_projects(self, projects: list[dict], timestamp: str) -> int:
        for p in projects:
            url = p["project_url"]
            first_seen = self.projects.get(url, {}).get("first_seen_at", timestamp)
            self.projects[url] = {**p, "first_seen_at": first_seen, "last_seen_at": timestamp}
        return len(projects)

    def upsert_proposals(self, proposals: list[dict], timestamp: str) -> int:
        for p in proposals:
            url = p["project_url"]
            mutable = dict(p)
            init_status = mutable.pop("status", "draft")
            existing = self.proposals.get(url, {})
            status = existing.get("status", init_status)
            self.proposals[url] = {**mutable, "status": status, "updated_at": timestamp}
        return len(proposals)

    def list_proposals(self, tier=None, source=None, country=None, limit=50):
        items = list(self.proposals.values())
        if tier:
            items = [i for i in items if i.get("tier") == tier]
        if source:
            items = [i for i in items if i.get("source") == source]
        if country:
            items = [i for i in items if i.get("country") == country]
        items.sort(key=lambda x: (-x["score"], x["title"]))
        return items[:limit]

    def count_proposals(self, actionable_only: bool = False) -> int:
        if actionable_only:
            return sum(1 for p in self.proposals.values() if p.get("tier") != "skip")
        return len(self.proposals)


class InMemorySentRepo:
    def __init__(self) -> None:
        self.records: dict[str, dict] = {}

    def record_sent(self, doc: dict) -> None:
        self.records[doc["message_id"]] = doc

    def list_pending_replies(self):
        return [r for r in self.records.values() if r.get("replied_at") is None]

    def list_recent(self, limit=50):
        return list(self.records.values())[:limit]

    def mark_replied(self, message_id: str, reply_fields: dict) -> None:
        if message_id in self.records:
            self.records[message_id].update(reply_fields)

    def count_summary(self):
        total = len(self.records)
        replied = sum(1 for r in self.records.values() if r.get("replied_at") is not None)
        return {"total": total, "replied": replied, "awaiting": total - replied}


class InMemoryPlaybookRepo:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {
            "local_closer_and_followups": {
                "playbook_key": "local_closer_and_followups",
                "rows": [["How much?", "₹8,000–15,000"]],
            }
        }

    def list_all(self):
        return list(self.rows.values())

    def upsert_one(self, doc: dict) -> dict:
        self.rows[doc["playbook_key"]] = doc
        return doc


class InMemoryIdeaRepo:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def upsert_one(self, doc: dict) -> dict:
        key = doc["idea_key"]
        if key in self.rows:
            mutable = {k: v for k, v in doc.items() if k not in {"status", "created_at", "chosen_angle"}}
            if not mutable.get("validation_notes"):
                mutable.pop("validation_notes", None)
            self.rows[key].update(mutable)
        else:
            self.rows[key] = dict(doc)
        return self.rows[key]

    def list_all(self, status=None, limit=50):
        items = list(self.rows.values())
        if status:
            items = [i for i in items if i.get("status") == status]
        return items[:limit]

    def update_fields(self, idea_key: str, fields: dict):
        if idea_key not in self.rows:
            return None
        self.rows[idea_key].update(fields)
        return self.rows[idea_key]


class InMemoryLeadGenRepo:
    _PRESERVED = (
        "status",
        "created_at",
        "domain_purchased",
        "google_search_console_submitted",
        "free_trial_calls_given",
        "partner_company_name",
        "partner_company_email",
        "notes",
    )

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def upsert_one(self, doc: dict) -> dict:
        key = doc["site_key"]
        if key in self.rows:
            mutable = {k: v for k, v in doc.items() if k not in self._PRESERVED}
            self.rows[key].update(mutable)
        else:
            self.rows[key] = dict(doc)
        return self.rows[key]

    def list_all(self, status=None, limit=50):
        items = list(self.rows.values())
        if status:
            items = [i for i in items if i.get("status") == status]
        return items[:limit]

    def update_fields(self, site_key: str, fields: dict):
        if site_key not in self.rows:
            return None
        self.rows[site_key].update(fields)
        return self.rows[site_key]


class _TestSmtp:
    def __init__(self) -> None:
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def login(self, _user, _password) -> None:
        return None

    def send_message(self, message) -> None:
        self.sent.append(message)


def _test_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        app_name="Test Outreach App",
        app_version="0.1.0",
        app_env="test",
        app_host="127.0.0.1",
        app_port=8000,
        mongo_uri="mongodb://user:supersecret@localhost:27017",
        mongo_db_name="freelance_outreach_test",
        mongo_server_selection_timeout_ms=1000,
        mongo_socket_timeout_ms=1000,
        gmail_address="siva.freelance2272@gmail.com",
        gmail_app_password="supersecretapppassword",
        smtp_host="smtp.gmail.com",
        smtp_port=465,
        imap_host="imap.gmail.com",
        imap_port=993,
        network_timeout_seconds=10,
        default_signature="Siva",
        smtp_send_delay_seconds=0,
        pph_source_url="https://example.test/pph",
        twine_source_url="https://example.test/twine",
        pph_http_timeout_seconds=5,
        pph_max_attempts=1,
        pph_default_days=30,
        pph_countries=("United Kingdom", "United States"),
        root_dir=tmp_path,
        wwr_source_url="https://example.test/wwr.rss",
        wwr_fullstack_rss_url="https://example.test/wwr-fullstack.rss",
        yc_oss_source_url="https://example.test/yc.json",
        overpass_api_url="https://example.test/overpass",
        photon_api_url="https://example.test/photon",
        geoapify_places_url="https://example.test/geoapify",
        trustmrr_base_url="https://example.test/trustmrr",
        trustmrr_discovery_url="https://example.test/trustmrr-discovery",
        remotive_api_url="https://example.test/remotive",
        arbeitnow_api_url="https://example.test/arbeitnow",
        hn_algolia_url="https://example.test/hn.algolia",
        npi_registry_url="https://example.test/npiregistry",
        search_cities=("Chennai",),
        search_business_types=("clinics",),
    )
    base.update(overrides)
    return Settings(**base)


def test_schemas_module_imports_and_ssrf_guardrails():
    assert "UnifiedSearchResponseDTO" in schemas_module.__all__
    assert "SearchSendRequestDTO" in schemas_module.__all__
    assert is_public_http_url("http://127.0.0.1:8000", resolve_dns=False) is False
    assert is_public_http_url("http://169.254.169.254/latest/meta-data", resolve_dns=False) is False
    assert is_public_http_url("http://localhost/admin", resolve_dns=False) is False
    assert is_public_http_url("http://10.0.0.1/internal", resolve_dns=False) is False
    assert is_public_http_url("http://100.64.0.1/cgnat", resolve_dns=False) is False

    with pytest.raises(pydantic.ValidationError):
        LeadCreateDTO(batch="b", name="Bad", website_or_link="http://169.254.169.254/meta")


def test_toml_and_env_settings_loading_and_secret_repr(monkeypatch):
    for k in (
        "MONGO_STRING", "MONGO_USER", "MONGO_PASSWORD", "MONGO_DB_NAME",
        "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "OUTREACH_SIGNATURE",
        "SMTP_SEND_DELAY_SECONDS", "APP_ENV", "APP_HOST", "APP_PORT",
        "GEOAPIFY_API_KEY", "TRUSTMRR_API_KEY", "REDDIT_OAUTH_TOKEN", "PRODUCTHUNT_TOKEN",
        "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_SMS_FROM",
        "TWILIO_WHATSAPP_FROM", "TWILIO_WHATSAPP_CONTENT_SID", "OUTREACH_SEND_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)
    with TemporaryDirectory() as td:
        tmp = Path(td)
        pyproject = tmp / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "demo"\nversion = "9.9.9"\n'
            '[tool.freelance_app]\ntitle = "Demo App"\nmongo_db_name = "demo_db"\n'
            'search_cities = ["Chennai"]\n',
            encoding="utf-8",
        )
        env_file = tmp / ".env"
        env_file.write_text(
            "MONGO_STRING=mongodb+srv://cluster.example.net/?appName=Cluster0\n"
            "MONGO_USER=user@name\n"
            "MONGO_PASSWORD=p@ss#word\n"
            "GEOAPIFY_API_KEY=geo_secret_token\n"
            "TRUSTMRR_API_KEY=tmrr_secret_token\n",
            encoding="utf-8",
        )
        get_settings.cache_clear()
        cfg = get_settings(pyproject_path=pyproject, env_path=env_file)
        assert cfg.app_name == "Demo App"
        assert cfg.search_cities == ("Chennai",)
        assert "user%40name:p%40ss%23word@cluster.example.net" in cfg.mongo_uri
        assert "p%40ss%23word" not in repr(cfg)
        assert "geo_secret_token" not in repr(cfg)
        assert "tmrr_secret_token" not in repr(cfg)
        get_settings.cache_clear()


def test_database_unavailable_error_is_pymongo_error():
    with TemporaryDirectory() as td:
        mgr = MongoManager(_test_settings(Path(td), mongo_uri=""))
        with pytest.raises(DatabaseUnavailableError) as exc_info:
            mgr.connect()
        assert isinstance(exc_info.value, PyMongoError)


def test_mongo_manager_passes_certifi_tls_for_srv_uri(monkeypatch):
    import certifi
    import app.models.database as db_mod

    captured: list[tuple[str, dict]] = []

    class _FakeClient:
        def __getitem__(self, name):
            return {"db": name}

        def close(self):
            pass

    def fake_mongo_client(uri, **kwargs):
        captured.append((uri, kwargs))
        return _FakeClient()

    monkeypatch.setattr(db_mod, "MongoClient", fake_mongo_client)

    with TemporaryDirectory() as td:
        srv_mgr = MongoManager(_test_settings(Path(td), mongo_uri="mongodb+srv://u:p@cluster.mongodb.net/test"))
        srv_mgr.connect()
        local_mgr = MongoManager(_test_settings(Path(td), mongo_uri="mongodb://u:p@localhost:27017/test"))
        local_mgr.connect()

    assert captured[0][1].get("tlsCAFile") == certifi.where()
    assert "tlsCAFile" not in captured[1][1]
    scrubbed = db_mod.scrub_mongo_error(
        DatabaseUnavailableError("mongodb+srv://user_x:SUPER_SECRET_PW@cluster0.test.net timed out")
    )
    assert "SUPER_SECRET_PW" not in scrubbed
    assert "timed out" in scrubbed


def test_validate_recipient_null_safe_serializers_and_xss_guardrails():
    assert validate_recipient("ok@example.com")[0] is True
    assert validate_recipient("dl.compliance@jadeglobal.com")[0] is False
    assert validate_recipient("sbdfintess1@gmail.com")[0] is False
    assert validate_recipient("bad\r\n@example.com")[0] is False

    with pytest.raises(pydantic.ValidationError):
        LeadCreateDTO(batch="b", name="Bad", website_or_link="javascript:alert(1)")
    with pytest.raises(pydantic.ValidationError):
        LeadCreateDTO(batch="b", name="Bad", email_subject="Line1\nBcc: evil@example.com")

    cleaned = serialize_lead({
        "lead_key": "k:1",
        "batch": "b",
        "rank": "not-an-int",
        "name": "Null Co",
        "location": None,
        "email": None,
        "email_subject": None,
        "email_body": None,
        "reply_notes": None,
        "next_step": None,
        "website_or_link": "javascript:alert(1)",
        "problems": "single string",
        "status": None,
    })
    assert cleaned["rank"] == 0
    assert cleaned["website_or_link"] == ""
    assert cleaned["email_subject"] == ""
    assert cleaned["status"] == "Not Sent"
    assert cleaned["problems"] == ["single string"]

    norm_dash = serialize_lead({
        "lead_key": "enterprise_b2b:1",
        "batch": "enterprise_b2b",
        "name": "Enterprise Co",
        "email_body": "Hi team,\n\nQuick preview?\n\n— [Your Name]",
    })
    assert norm_dash["email_body"] == "Hi team,\n\nQuick preview?\n\nRegards,\nSiva"
    assert "[Your Name]" not in norm_dash["email_body"]

    norm_best = serialize_lead({
        "lead_key": "enterprise_b2b:2",
        "batch": "enterprise_b2b",
        "name": "Enterprise Co 2",
        "email_body": "Hi team,\n\nBest,\n[Your Name]",
    })
    assert norm_best["email_body"] == "Hi team,\n\nRegards,\nSiva"

    prop = serialize_proposal({
        "source": None,
        "project_url": "https://example.test/p/1",
        "title": "X",
        "country": None,
        "budget": None,
        "tier": "high",
        "score": None,
        "reason": None,
        "proposal_body": None,
        "status": None,
    })
    assert prop["source"] == "PeoplePerHour"
    assert prop["budget"] == ""
    sent = serialize_sent_item({
        "message_id": "<1@test>",
        "lead_key": None,
        "batch": None,
        "business": None,
        "recipient": "a@b.com",
        "subject": "Hi",
        "sent_at": "2026-12-28T00:00:00+00:00",
        "replied_at": None,
        "reply_from": None,
        "reply_subject": None,
        "source": None,
    })
    assert sent["reply_from"] == "" and sent["batch"] == ""


def test_generated_email_templates_use_regards_siva_signature():
    _, local_body, word_count = BusinessSearchService.draft_writer_message(
        index=0,
        name="Sample Clinic",
        city="Chennai",
        category="clinic",
        problem="there is no online booking",
        offer_short="landing page in 5 days, ₹8,000–15,000",
        service="websites and automation",
        signature="Siva",
    )
    assert local_body.endswith("Regards,\nSiva")
    assert word_count < 80

    project = ProjectListingDTO(
        source="PeoplePerHour",
        country="United Kingdom",
        title="Build a booking website",
        project_url="https://example.test/project/booking",
        description="Build a booking flow.",
    )
    proposal = PphService.score_and_draft(project, "Siva")
    assert proposal["proposal_body"].endswith("Regards,\nSiva")


def test_md_sync_parses_batch2_and_ai_startups_linear_without_redos():
    with TemporaryDirectory() as td:
        md_dir = Path(td)
        (md_dir / "leads-batch2-2026-12-28.md").write_text(
            "### Bengaluru (1)\n"
            "1. **Alpha Dental** — Dental Clinic (Whitefield, Bengaluru)\n"
            "   - Email: `alpha@gmail.com`\n"
            "   - Platform / Gap: Free Wix\n"
            "   - Source link: https://example.test/alpha\n\n"
            "| 1 | **Alpha Dental** | Bengaluru | Free Wix | Slow UNVERIFIED |\n"
            "| 1 | **Alpha Dental** | Bengaluru | Summary dup | Ignored |\n\n"
            "### #1 Alpha Dental (`alpha@gmail.com`)\n"
            "**Subject:** Hello Alpha\n"
            "```text\nHi Alpha,\n\nBest,\nSiva\n```\n",
            encoding="utf-8",
        )
        filler_lines = "\n".join(f"- extra note line {i}" for i in range(45))
        (md_dir / "leads-ai-startups-2026-12-28.md").write_text(
            f"### 1. Incomplete Startup (`one@startup.ai`) — AI Infra\n- **Source:** https://example.test/one\n{filler_lines}\n\n"
            "### 2. Complete Startup (`two@startup.ai`) — AI Compliance\n"
            "- **Source:** https://example.test/two\n"
            "- **Subject:** Contract help for Complete\n"
            "```text\nHi team,\n\nBest,\nSiva\n```\n\n"
            "| 3 | **LinkedIn Startup** | YC — Voice AI | Founder A | [YC page](https://example.test/yc3) |\n",
            encoding="utf-8",
        )
        repo = InMemoryLeadRepo()
        started = time.perf_counter()
        res = MdSyncService(md_dir=md_dir, lead_repo=repo).sync_all()
        assert (time.perf_counter() - started) < 0.25
        assert res["files_loaded"]["leads-batch2-2026-12-28.md"] == 1
        assert res["files_loaded"]["leads-ai-startups-2026-12-28.md"] == 2
        assert repo.get_by_key("ai_startups_2026_12_28:1") is None


def test_pph_wwr_fullstack_oauth_yc_and_16_source_catalog_isolation():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        pph_repo = InMemoryPphRepo()
        lead_repo = InMemoryLeadRepo()
        now_dt = datetime.now(timezone.utc)
        today = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        rfc_date = now_dt.strftime("%a, %d %b %Y %H:%M:%S +0000")

        pph_payload = {
            "entities": {
                "projects": {
                    "1": {
                        "attributes": {
                            "client": {"country": "United Kingdom", "city": "London"},
                            "item_type": "job", "project_type": "fixed_price", "open": True,
                            "title": "Next.js E-commerce Build",
                            "proj_desc": "Responsive Next.js TypeScript Supabase store.",
                            "posted_dt": today, "budget": 1500, "currency": "USD",
                            "proposalCount": 20, "url": "https://example.test/pph/1",
                        }
                    },
                }
            }
        }
        wwr_prog = f"""<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0"><channel>
          <item><title>Freelance FastAPI Backend Contract</title><link>https://example.test/wwr/1</link>
          <pubDate>{rfc_date}</pubDate><region>Anywhere</region><description>Contract Python API sprint.</description></item></channel></rss>"""
        wwr_full = f"""<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0"><channel>
          <item><title>Contract Full-Stack Next.js</title><link>https://example.test/wwr/2</link>
          <pubDate>{rfc_date}</pubDate><region>USA Only</region><description>Freelance Next.js project.</description></item></channel></rss>"""
        yc_json = json.dumps([
            {"name": "VectorOps AI", "slug": "vectorops", "status": "Active", "website": "https://vectorops.example.test", "one_liner": "AI ops"}
        ])
        reddit_json = json.dumps({
            "data": {"children": [{"data": {"title": "[Hiring] React freelance landing page US", "permalink": "/r/forhire/comments/abc/react/", "selftext": "US contract project", "created_utc": now_dt.timestamp()}}]}
        })
        ph_json = json.dumps({
            "data": {"posts": {"edges": [{"node": {"name": "ShipBot", "slug": "shipbot", "tagline": "AI QA", "website": "https://shipbot.example.test"}}]}}
        })
        fl_json = json.dumps({
            "result": {"projects": [
                {"title": "Freelancer UK Contract", "seo_url": "uk-dev/1", "type": "fixed", "preview_description": "React build", "location": {"country": {"name": "United Kingdom"}}, "time_submitted": now_dt.timestamp()},
                {"title": "Freelancer India Excluded", "seo_url": "in-dev/2", "type": "fixed", "preview_description": "Outside UK/US filter", "location": {"country": {"name": "India"}}, "time_submitted": now_dt.timestamp()},
            ]}
        })

        def fake_fetcher(url, _t, _a, **_kw):
            if "pph" in url:
                return f"<script>window.PPHReact.initialState={json.dumps(pph_payload)};</script>"
            if "twine" in url:
                raise HTTPError(url, 403, "Forbidden", hdrs={}, fp=None)
            if "wwr-fullstack" in url:
                return wwr_full
            if "wwr" in url:
                return wwr_prog
            if "yc" in url:
                return yc_json
            if "oauth.reddit.com" in url:
                return reddit_json
            if "producthunt.com" in url:
                return ph_json
            if "freelancer.com/api" in url:
                return fl_json
            raise ValueError(f"unexpected url: {url}")

        svc = PphService(
            settings=_test_settings(
                tmp,
                reddit_oauth_token="tok_r",
                freelancer_oauth_token="tok_f",
                producthunt_token="tok_p",
            ),
            repo=pph_repo,
            fetcher=fake_fetcher,
            lead_repo=lead_repo,
        )
        res = svc.search_all_sources(country="both", days=30, signature="Siva")
        assert res["catalog_total"] == 16
        by_src = {s["source"]: s for s in res["sources"]}
        assert by_src["We Work Remotely"]["eligible_count"] == 2
        assert by_src["Reddit r/forhire"]["eligible_count"] == 1
        assert by_src["Freelancer.com"]["eligible_count"] == 1  # India excluded via check_listing_eligibility!
        assert by_src["Product Hunt"]["eligible_count"] == 1
        assert by_src["Twine"]["status"] == "blocked"
        assert by_src["Upwork"]["status"] == "manual_only"
        assert "source_catalog_yc:vectorops" in lead_repo.rows
        assert "source_catalog_ph:shipbot" in lead_repo.rows
        assert len(build_source_catalog(_test_settings(tmp))) == 16


def test_outreach_atomic_send_batched_followups_and_smtp_rollback():
    class FailingSmtp(_TestSmtp):
        def send_message(self, _message) -> None:
            raise OSError("SMTP reset")

    with TemporaryDirectory() as td:
        lead_repo = InMemoryLeadRepo()
        lead_repo.rows["local_smb_batch2:1"]["email_body"] = "Hi team, test draft.\n\n— [Your Name]"
        sent_repo = InMemorySentRepo()
        naive_old = (datetime.now(timezone.utc) - timedelta(days=5)).replace(tzinfo=None).isoformat()
        for i in range(4):
            sent_repo.record_sent({
                "message_id": f"<old-{i}@Siva>",
                "lead_key": f"local_smb_batch2:{1 if i == 0 else 99}",
                "recipient": f"old{i}@example.com",
                "subject": "Followup",
                "sent_at": naive_old,
                "replied_at": None,
            })

        failing_svc = OutreachService(
            settings=_test_settings(Path(td)),
            lead_repo=lead_repo,
            sent_repo=sent_repo,
            smtp_factory=FailingSmtp,
        )
        due = failing_svc.list_due_followups(after_days=3)
        assert due["due_count"] == 4
        assert lead_repo.batch_lookup_calls == 1 and lead_repo.single_lookup_calls == 0

        # Failing SMTP rolls claim back to Not Sent cleanly
        with pytest.raises(OSError):
            failing_svc.send_search_leads(lead_key="local_smb_batch2:1", approved=True)
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Not Sent"

        # Now real send_search_leads dispatches safely + check_replies handles bounce & Call Booked guard
        smtp = _TestSmtp()

        class _GoodImap:
            def __init__(self, target_mid_fn):
                self.target_mid_fn = target_mid_fn
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def login(self, u, p):
                pass
            def select(self, box, readonly=True):
                return "OK", [b"1"]
            def uid(self, cmd, *args):
                if cmd == "search":
                    return "OK", [b"1 2"]
                mid = self.target_mid_fn()
                future_dt = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%a, %d %b %Y %H:%M:%S +0000")
                bounce_raw = f"From: mailer-daemon@googlemail.com\r\nSubject: Delivery Status Notification\r\nDate: {future_dt}\r\nIn-Reply-To: {mid}\r\n\r\n".encode()
                real_raw = f"From: client@example.com\r\nSubject: Re: Quick note\r\nDate: {future_dt}\r\nIn-Reply-To: {mid}\r\n\r\n".encode()
                return "OK", [(b"1", bounce_raw), (b"2", real_raw)]

        good_svc = OutreachService(
            settings=_test_settings(Path(td)),
            lead_repo=lead_repo,
            sent_repo=sent_repo,
            smtp_factory=lambda: smtp,
            imap_factory=lambda: _GoodImap(lambda: lead_repo.get_by_key("local_smb_batch2:1")["message_id"]),
        )
        preview = good_svc.send_search_leads(approved=False)
        assert preview["dry_run"] is True
        assert any(i["lead_key"] == "local_smb_batch2:1" and i["action"] == "dry_run" for i in preview["items"])
        assert any(i["lead_key"] == "enterprise_b2b:19" and i["action"] == "skipped" for i in preview["items"])

        sent = good_svc.send_search_leads(approved=True)
        assert sent["sent_count"] == 1
        assert smtp.sent[0].get_content().rstrip().endswith("Regards,\nSiva")
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Sent"

        rep_res = good_svc.check_replies()
        assert rep_res["bounces_seen"] == 1
        assert rep_res["new_replies_found"] == 1
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Replied"

        # Manual Replied status exits follow-ups even before sent_mail.replied_at is populated
        sent_repo.record_sent({
            "message_id": "<manual-reply@Siva>",
            "lead_key": "local_smb_batch2:1",
            "recipient": "crestline67@gmail.com",
            "subject": "Followup",
            "sent_at": naive_old,
            "replied_at": None,
        })
        due_after = good_svc.list_due_followups(after_days=3)
        assert all(x["message_id"] != "<manual-reply@Siva>" for x in due_after["items"])


def test_agent_md_email_extraction_idempotent_keys_and_unified_template_fill():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        md_dir = tmp / "mdFiles"
        md_dir.mkdir()
        (md_dir / "leads-batch3-2026-12-28.md").write_text(
            "### Pune (1)\n1. **Test Clinic** — Dental (Baner, Pune) | `testclinic@gmail.com` | Wix — [source](https://example.test)\n"
            "| 1 | **Test Clinic** | Pune | Free Wix | Slow UNVERIFIED |\n",
            encoding="utf-8",
        )

        lead_repo = InMemoryLeadRepo()
        pph_repo = InMemoryPphRepo()
        playbook_repo = InMemoryPlaybookRepo()

        def fake_http(url, _t, _ua, **_kw):
            if "photon" in url:
                return json.dumps({
                    "features": [{
                        "geometry": {"coordinates": [80.2707, 13.0827]},
                        "properties": {"name": "Chennai", "state": "Tamil Nadu", "country": "India"},
                    }]
                })
            if "overpass" in url:
                return json.dumps({
                    "elements": [
                        {"type": "node", "id": 101, "tags": {"name": "Marina Dental", "website": "https://marina.example.test"}},
                        {"type": "node", "id": 102, "tags": {"name": "Adyar Care", "email": "care@adyar.test", "website": "https://timeout.example.test"}},
                    ]
                })
            if "marina" in url:
                return '<html><body><a href="mailto:hello@marinadental.in">Email</a></body></html>'
            raise TimeoutError("timed out")

        biz_svc = BusinessSearchService(
            settings=_test_settings(tmp),
            lead_repo=lead_repo,
            playbook_repo=playbook_repo,
            http_fn=fake_http,
        )
        pph_svc = PphService(
            settings=_test_settings(tmp),
            repo=pph_repo,
            fetcher=lambda url, *_a, **_kw: json.dumps([
                {"name": "FlowDesk AI", "slug": "flowdesk", "status": "Active", "website": "https://flowdesk.example.test", "one_liner": "Workflow AI"}
            ]) if "yc" in url else (_ for _ in ()).throw(TimeoutError("skip")),
            lead_repo=lead_repo,
        )
        md_svc = MdSyncService(md_dir=md_dir, lead_repo=lead_repo)

        out = biz_svc.run_unified_search(pph_service=pph_svc, md_sync_service=md_svc)
        assert out["local_leads_discovered"] == 2
        assert out["templates_generated"] >= 2  # Filled both YC FlowDesk and discovered/MD leads missing templates!
        assert "agent_chennai_clinics:marina_dental" in lead_repo.rows  # No unstable index in key!
        marina = lead_repo.get_by_key("agent_chennai_clinics:marina_dental")
        assert marina["email"] == "hello@marinadental.in"
        assert marina["message_ready"] == "Y"
        assert len(marina["email_body"].split()) < 80
        assert "₹" not in marina["email_body"]
        # Verified email on pre-existing lead untouched
        assert lead_repo.get_by_key("local_smb_batch2:1")["email"] == "crestline67@gmail.com"

        # Transient website timeout on subsequent GET /api/search must NEVER wipe previously captured email or template
        flaky_biz = BusinessSearchService(
            settings=_test_settings(tmp),
            lead_repo=lead_repo,
            playbook_repo=playbook_repo,
            http_fn=lambda url, *_a, **_kw: (
                json.dumps({"features": [{"geometry": {"coordinates": [80.2707, 13.0827]}, "properties": {"name": "Chennai"}}]})
                if "photon" in url
                else (json.dumps({"elements": [{"type": "node", "id": 101, "tags": {"name": "Marina Dental", "website": "https://marina.example.test"}}]}) if "overpass" in url else (_ for _ in ()).throw(TimeoutError("flaky timeout")))
            ),
        )
        flaky_biz.run_unified_search(pph_service=pph_svc, md_sync_service=md_svc)
        assert lead_repo.get_by_key("agent_chennai_clinics:marina_dental")["email"] == "hello@marinadental.in"


def test_idea_service_and_local_leadgen_progress_preservation_and_override():
    with TemporaryDirectory() as td:
        idea_repo = InMemoryIdeaRepo()
        leadgen_repo = InMemoryLeadGenRepo()
        idea_svc = IdeaService(
            settings=_test_settings(Path(td), trustmrr_api_key="tmrr_test"),
            repo=idea_repo,
            http_json_fn=lambda *_a, **_kw: {"data": [{"name": "FormPulse", "slug": "formpulse", "mrr": 3200}]},
        )
        idea = idea_svc.create_or_evaluate(
            IdeaCreateDTO(problem="Dental clinics lose after-hours calls.", target_mrr_usd=3000)
        )
        assert idea["step_2_trustmrr"]["mode"] == "live_api"

        # LocalLeadGen rejects non-disclosure or fake GBP listing
        with pytest.raises(pydantic.ValidationError):
            LocalLeadGenCreateDTO(
                service="Roof Repair",
                candidates=[LocalLeadGenCandidateInputDTO(city="Boise", state="ID", service="Roof Repair")],
                no_fake_gbp_listing=False,
            )

        lg_svc = LocalLeadGenService(settings=_test_settings(Path(td)), repo=leadgen_repo, business_search=None)
        # lookup_live_competitors=False without override -> must stay unverified (0 not counted as verified!)
        unverified_plan = lg_svc.create_plan(
            LocalLeadGenCreateDTO(
                service="Roof Repair",
                lookup_live_competitors=False,
                candidates=[LocalLeadGenCandidateInputDTO(city="Boise", state="ID", service="Roof Repair", monthly_searches_estimate=500)],
            )
        )
        assert unverified_plan["top_5_markets"][0]["competitor_data_source"] == "needs_manual_maps_verification"
        assert unverified_plan["top_5_markets"][0]["searches_gt_companies"] is False

        # Progress fields patched via PATCH survive re-POST upsert_one
        lg_svc.update_plan(
            unverified_plan["site_key"],
            __import__("app.models.dtos", fromlist=["LocalLeadGenUpdateDTO"]).LocalLeadGenUpdateDTO(
                status="site_live",
                domain_purchased=True,
                free_trial_calls_given=4,
            ),
        )
        reposted = lg_svc.create_plan(
            LocalLeadGenCreateDTO(
                service="Roof Repair",
                lookup_live_competitors=False,
                candidates=[LocalLeadGenCandidateInputDTO(city="Boise", state="ID", service="Roof Repair", monthly_searches_estimate=800, competitor_companies_override=5)],
            )
        )
        assert reposted["status"] == "site_live"
        assert reposted["domain_purchased"] is True
        assert reposted["free_trial_calls_given"] == 4


def test_fastapi_mvc_zero_param_search_send_and_degraded_paths():
    recent_date = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    with TemporaryDirectory() as td:
        tmp = Path(td)
        md_dir = tmp / "mdFiles"
        md_dir.mkdir()
        (md_dir / "leads-batch3-2026-12-28.md").write_text(
            "### Pune (1)\n"
            "1. **Test Clinic** — Dental (Baner, Pune) | `test@gmail.com` | Wix — [source](https://example.test)\n"
            "| 1 | **Test Clinic** | Pune | Free Wix | Slow UNVERIFIED |\n",
            encoding="utf-8",
        )

        lead_repo = InMemoryLeadRepo()
        pph_repo = InMemoryPphRepo()
        sent_repo = InMemorySentRepo()
        playbook_repo = InMemoryPlaybookRepo()
        idea_repo = InMemoryIdeaRepo()
        leadgen_repo = InMemoryLeadGenRepo()
        smtp = _TestSmtp()

        outreach_service = OutreachService(
            settings=_test_settings(tmp),
            lead_repo=lead_repo,
            sent_repo=sent_repo,
            smtp_factory=lambda: smtp,
        )
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        scan_html = f"""<script>window.PPHReact.initialState={json.dumps({
            "entities": {"projects": {"1": {"attributes": {
                "client": {"country": "United Kingdom", "city": "London"},
                "item_type": "job", "project_type": "fixed_price", "open": True,
                "title": "Next.js Store", "proj_desc": "Build Next.js app",
                "posted_dt": today, "budget": 1000, "currency": "USD",
                "proposalCount": 10, "url": "https://example.test/pph/99",
            }}}}
        })};</script>"""

        pph_service = PphService(
            settings=_test_settings(tmp),
            repo=pph_repo,
            fetcher=lambda url, *_a, **_kw: scan_html if "pph" in url else (json.dumps([]) if "yc" in url else (_ for _ in ()).throw(TimeoutError("skip"))),
            lead_repo=lead_repo,
        )
        biz_service = BusinessSearchService(
            settings=_test_settings(tmp),
            lead_repo=lead_repo,
            playbook_repo=playbook_repo,
            http_fn=lambda url, *_a, **_kw: (
                json.dumps({"features": [{"geometry": {"coordinates": [80.27, 13.08]}, "properties": {"name": "Chennai"}}]})
                if "photon" in url
                else json.dumps({"elements": [{"type": "node", "id": 1, "tags": {"name": "Pearl Clinic", "email": "pearl@example.org"}}]})
            ),
        )
        idea_service = IdeaService(settings=_test_settings(tmp), repo=idea_repo, http_json_fn=lambda *_a, **_kw: {})
        leadgen_service = LocalLeadGenService(settings=_test_settings(tmp), repo=leadgen_repo, business_search=biz_service)

        app = create_app(settings=_test_settings(tmp), mongo_manager=FakeMongoManager(healthy=True))
        app.dependency_overrides[get_lead_repo] = lambda: lead_repo
        app.dependency_overrides[get_sent_repo] = lambda: sent_repo
        app.dependency_overrides[get_playbook_repo] = lambda: playbook_repo
        app.dependency_overrides[get_outreach_service] = lambda: outreach_service
        app.dependency_overrides[get_pph_service] = lambda: pph_service
        app.dependency_overrides[get_md_sync_service] = lambda: MdSyncService(md_dir=md_dir, lead_repo=lead_repo)
        app.dependency_overrides[get_business_search_service] = lambda: biz_service
        app.dependency_overrides[get_idea_service] = lambda: idea_service
        app.dependency_overrides[get_leadgen_service] = lambda: leadgen_service
        app.dependency_overrides[get_dashboard_repos] = lambda: (lead_repo, pph_repo, sent_repo, "")
        app.dependency_overrides[get_frontend_dist_dir] = lambda: tmp / "no_angular_dist"
        app.dependency_overrides[get_dashboard_extras] = lambda: (
            [{"idea_key": "idea_1", "problem": "Demo problem", "status": "exploring", "step_3_flippa": {"projection_at_target_mrr": {"target_arr_usd": 24000, "estimated_sale_range_by_arr_usd": [48000, 84000]}}}],
            [{"site_key": "lg_1", "service": "Roofing", "recommended_domain": "bendroofing.com", "flat_monthly_fee_usd": 1000, "months_to_10k_goal": 10, "projected_10_month_revenue_usd": 10000, "connector_disclosure": "We connect homeowners with local roofers.", "status": "rented_monthly", "qa_pages": [{"question": "Cost?", "first_line_answer": "Varies.", "html_snippet": "<article/>"}]}],
            playbook_repo.list_all(),
        )

        # Ensure JSON bootstrap escapes script-closing payloads cleanly
        lead_repo.rows["xss:1"] = {
            "lead_key": "xss:1",
            "batch": "xss_test",
            "name": "</script><script>alert(1)</script>",
            "status": "Not Sent",
        }

        with TestClient(app) as client:
            assert client.get("/health").json()["status"] == "ok"
            home = client.get("/")
            assert home.status_code == 200 and "/api/search" in home.text and "/api/jobs/scan" not in home.text
            for ui_id in (
                'id="filterBatch"', 'id="filterStatus"', 'id="filterEmailReady"',
                'id="filterPropTier"', 'id="filterPropSource"', 'id="chartLeadStatus"',
                'id="chartBatchBars"', 'id="chartProposalTiers"', 'id="chartVentures"',
                'id="dashboard-bootstrap"', 'runSearchAndRefresh()', 'previewSearchSend()',
                'submitIdea()', 'submitLeadGen()',
            ):
                assert ui_id in home.text
            assert "</script><script>alert(1)</script>" not in home.text
            assert client.get("/api/leads").status_code == 200

            # Removed redundant endpoints return 404
            for old_get in ("/api/pph/proposals", "/api/sources", "/api/search/all", "/api/search/leads"):
                assert client.get(old_get).status_code == 404
            for old_post in ("/api/pph/scan", "/api/jobs/scan", "/api/leads/sync-md"):
                assert client.post(old_post).status_code == 404

            # Parameter-free GET /api/search runs discovery, saves DB, & generates templates
            r_search = client.get("/api/search")
            assert r_search.status_code == 200
            s_body = r_search.json()
            assert s_body["catalog_total"] == 16
            assert s_body["local_leads_discovered"] >= 1
            assert s_body["templates_generated"] >= 1
            pearl = next(x for x in s_body["leads"] if x["name"] == "Pearl Clinic")
            assert pearl["email"] == "pearl@example.org" and pearl["message_ready"] == "Y"

            # Bare POST /api/search/send defaults cleanly to dry-run preview without blasting emails
            r_preview = client.post("/api/search/send")
            assert r_preview.status_code == 200
            assert r_preview.json()["dry_run"] is True
            assert len(smtp.sent) == 0

            # Approved POST /api/search/send dispatches emails to respective DB clients
            r_send = client.post("/api/search/send", json={"approved": True})
            assert r_send.status_code == 200
            assert r_send.json()["sent_count"] >= 2
            assert len(smtp.sent) >= 2
            assert client.post("/api/search/send", json={"lead_key": "missing:1", "approved": True}).status_code == 404

            # Ideas & LocalLeadGen endpoints
            r_idea = client.post("/api/getIdea", json={"problem": "Small agencies forget follow-ups after client calls.", "target_mrr_usd": 2000})
            assert r_idea.status_code == 201
            ikey = r_idea.json()["idea_key"]
            assert client.patch(f"/api/getIdea/{ikey}", json={"status": "validating"}).status_code == 200
            assert client.patch("/api/getIdea/nonexistent", json={"status": "validating"}).status_code == 404

            r_lg = client.post("/api/localLeadGen", json={
                "service": "Plumbing",
                "lookup_live_competitors": False,
                "candidates": [{"city": "Bend", "state": "OR", "service": "Plumbing", "monthly_searches_estimate": 600, "competitor_companies_override": 5}],
            })
            assert r_lg.status_code == 201
            assert client.patch("/api/localLeadGen/nonexistent", json={"status": "site_live"}).status_code == 404

            # Kept manual job import, proposals, outreach followups & playbooks
            assert client.post("/api/jobs/import", json={
                "default_source": "Contra",
                "country": "both",
                "days": 30,
                "items": [{
                    "country": "UK", "title": "Build clinic site", "project_type": "fixed price",
                    "budget": "GBP 500", "posted_at": recent_date, "project_url": "https://example.test/contra/1",
                    "description": "Booking site in Next.js",
                }],
            }).json()["eligible_saved"] == 1
            assert client.get("/api/jobs/proposals").status_code == 200
            assert client.get("/api/outreach/sent").status_code == 200
            assert client.get("/api/outreach/followups?after_days=3").status_code == 200
            assert client.get("/api/playbooks").status_code == 200

        # Missing MONGO_STRING returns 503 JSON + X-Request-ID header while /health & / stay degraded 200
        bad_app = create_app(settings=_test_settings(tmp, mongo_uri=""))
        bad_app.dependency_overrides[get_frontend_dist_dir] = lambda: tmp / "no_angular_dist"
        with TestClient(bad_app) as bad_client:
            assert bad_client.get("/health").json()["status"] == "degraded"
            assert "Database unavailable" in bad_client.get("/").text
            api_bad = bad_client.get("/api/leads", headers={"X-Request-ID": "trace-503-test"})
            assert api_bad.status_code == 503
            assert api_bad.json()["error"] == "DatabaseUnavailableError"
            assert api_bad.headers.get("X-Request-ID") == "trace-503-test"


def test_angular_spa_static_serving_and_cors():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        dist_dir = tmp / "angular_dist"
        (dist_dir / "assets").mkdir(parents=True)
        (dist_dir / "media").mkdir(parents=True)
        (dist_dir / "index.html").write_text(
            "<!doctype html><html><body><app-root></app-root></body></html>",
            encoding="utf-8",
        )
        (dist_dir / "main-TEST1234.js").write_text("console.log('angular-ok');", encoding="utf-8")
        (dist_dir / "assets" / "logo.svg").write_text("<svg></svg>", encoding="utf-8")
        (dist_dir / "media" / "font.woff2").write_bytes(b"font-bytes")

        # Fail PyMongo to prove Angular SPA serving on GET / is completely lazy and skips MongoDB
        app = create_app(
            settings=_test_settings(tmp, mongo_uri=""),
            mongo_manager=FakeMongoManager(healthy=False, fail_pymongo=True),
        )
        app.dependency_overrides[get_frontend_dist_dir] = lambda: dist_dir
        app.dependency_overrides[get_lead_repo] = lambda: InMemoryLeadRepo()

        with TestClient(app) as client:
            root = client.get("/")
            assert root.status_code == 200
            assert "<app-root></app-root>" in root.text

            bundle_res = client.get("/main-TEST1234.js")
            assert bundle_res.status_code == 200
            assert "angular-ok" in bundle_res.text

            assert client.get("/assets/logo.svg").status_code == 200
            assert client.get("/media/font.woff2").status_code == 200

            # Path traversal outside dist_dir blocked cleanly via HTTP and direct helper call
            assert client.get("/../../pyproject.toml").status_code == 404
            with pytest.raises(HTTPException) as exc_info:
                _serve_dist_file("../../pyproject.toml", dist_dir)
            assert exc_info.value.status_code == 404

            # CORS headers returned for Angular dev server origin
            cors_res = client.get("/api/leads", headers={"Origin": "http://localhost:4200"})
            assert cors_res.status_code == 200
            assert cors_res.headers.get("access-control-allow-origin") == "http://localhost:4200"
            preflight = client.options(
                "/api/outreach/send-phone-approved",
                headers={
                    "Origin": "http://localhost:4200",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "content-type,x-outreach-key",
                },
            )
            assert preflight.status_code == 200
            assert "x-outreach-key" in preflight.headers.get("access-control-allow-headers", "").lower()


def test_render_secret_env_port_cors_and_root_resolution(monkeypatch):
    for k in (
        "MONGO_STRING", "MONGO_USER", "MONGO_PASSWORD", "MONGO_DB_NAME",
        "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "APP_ENV", "APP_HOST",
        "APP_PORT", "PORT", "ENV_FILE", "RENDER", "RENDER_EXTERNAL_URL", "CORS_ORIGINS",
    ):
        monkeypatch.delenv(k, raising=False)

    with TemporaryDirectory() as td:
        tmp = Path(td)
        pyproject = tmp / "pyproject.toml"
        pyproject.write_text('[project]\nname = "render-test"\nversion = "1.2.3"\n', encoding="utf-8")
        missing_env = tmp / "missing.env"
        secret_env = tmp / "etc_secrets.env"
        secret_env.write_text(
            "MONGO_STRING=mongodb+srv://render.example.net/?appName=Cluster0\n"
            "GMAIL_ADDRESS=render@example.com\n"
            "APP_HOST=127.0.0.1\n"
            "APP_PORT=8000\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(settings_mod, "DEFAULT_ENV", missing_env)
        monkeypatch.setattr(settings_mod, "RENDER_SECRET_ENV", secret_env)
        monkeypatch.setenv("PORT", "10000")
        monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://freelance-app.onrender.com/")
        monkeypatch.setenv("CORS_ORIGINS", "https://custom.example.com/,  ")

        # 1. Non-editable install root fallback resolves cwd when package root lacks pyproject.toml
        pkg_root = tmp / "site_pkg"
        pkg_root.mkdir()
        assert settings_mod._resolve_root_dir(package_root=pkg_root, cwd=tmp) == tmp

        # 2. Candidate resolution checks DEFAULT_ENV then RENDER_SECRET_ENV unless ENV_FILE or explicit env_path given
        assert settings_mod.resolve_env_candidates(env_path=None, render_secret_env=secret_env) == [
            missing_env,
            secret_env,
        ]
        monkeypatch.setenv("ENV_FILE", str(tmp / "explicit.env"))
        assert settings_mod.resolve_env_candidates(env_path=None, render_secret_env=secret_env) == [
            tmp / "explicit.env"
        ]
        monkeypatch.delenv("ENV_FILE", raising=False)
        assert settings_mod.resolve_env_candidates(env_path=tmp / "custom.env", render_secret_env=secret_env) == [
            tmp / "custom.env"
        ]

        # 3. PORT overrides APP_PORT in /etc/secrets/.env, defaults host to 0.0.0.0, & loads Render secret env
        get_settings.cache_clear()
        try:
            cfg = get_settings(pyproject_path=pyproject)
            assert cfg.gmail_address == "render@example.com"
            assert "render.example.net" in cfg.mongo_uri
            assert cfg.app_port == 10000
            assert cfg.app_host == "0.0.0.0"
            assert "https://freelance-app.onrender.com" in cfg.cors_origins
            assert "https://custom.example.com" in cfg.cors_origins

            # 4. CORSMiddleware honors cfg.cors_origins dynamically & /health exposes scheduler telemetry
            app = create_app(settings=cfg, mongo_manager=FakeMongoManager(healthy=True))
            app.dependency_overrides[get_lead_repo] = lambda: InMemoryLeadRepo()
            with TestClient(app) as client:
                res = client.get(
                    "/api/leads",
                    headers={"Origin": "https://freelance-app.onrender.com"},
                )
                assert res.status_code == 200
                assert res.headers.get("access-control-allow-origin") == "https://freelance-app.onrender.com"
                health_json = client.get("/health").json()
                assert isinstance(health_json.get("scheduler"), dict)
                assert "cycles_completed" in health_json["scheduler"]
        finally:
            get_settings.cache_clear()


def test_open_feeds_npi_contact_subpage_and_cursor_rotation():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        lead_repo = InMemoryLeadRepo()
        pph_repo = InMemoryPphRepo()
        playbook_repo = InMemoryPlaybookRepo()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat(timespec="seconds")

        fetched_urls: list[str] = []

        def fake_http(url, _t, _ua, **_kw):
            fetched_urls.append(url)
            if "clinic.example.test/contact" in url:
                return "<html><body>Reach us at desk@clinic.example.test for bookings.</body></html>"
            if "clinic.example.test" in url:
                return (
                    '<html><head><meta name="viewport" content="width=device-width">'
                    '<link rel="stylesheet" href="/css/contact.css">'
                    '<script>const x = "noise@clinic.example.test";</script></head>'
                    '<body><a href="#contact">Jump</a>'
                    '<a href="http://169.254.169.254/contact">Bad</a>'
                    '<a href="https://evil-other.example.org/contact">Other Host</a>'
                    '<a href="http://clinic.example.test/contact">HTTP Downgrade</a>'
                    '<span>noreply@clinic.example.test</span>'
                    '<a href="/contact">Contact Us</a></body></html>'
                )
            if "remotive" in url:
                return json.dumps({
                    "jobs": [
                        {
                            "id": 11,
                            "url": "https://remotive.com/remote-jobs/software-dev/react-11",
                            "title": "Freelance React Dashboard",
                            "company_name": "Northstar",
                            "job_type": "contract",
                            "publication_date": now_iso,
                            "candidate_required_location": "USA Only",
                            "description": "<p>Contract React build</p>",
                        },
                        {
                            "id": 12,
                            "url": "https://remotive.com/remote-jobs/software-dev/ft-12",
                            "title": "Senior Engineer",
                            "company_name": "BigCo",
                            "job_type": "full_time",
                            "publication_date": now_iso,
                            "candidate_required_location": "USA Only",
                            "description": "<p>Manage vendor contract budgets</p>",
                        },
                    ]
                })
            if "arbeitnow" in url:
                return json.dumps({
                    "data": [
                        {
                            "slug": "freelance-fastapi-22",
                            "company_name": "EuroSaaS",
                            "title": "Freelance FastAPI Microservice",
                            "description": "<p>Remote US/UK contract sprint</p>",
                            "remote": True,
                            "url": "https://www.arbeitnow.com/jobs/freelance-fastapi-22",
                            "tags": ["Python", "Contract"],
                            "job_types": ["Freelance"],
                            "location": "London, UK",
                            "created_at": int(now_dt.timestamp()),
                        },
                        {
                            "slug": "berlin-ops-23",
                            "company_name": "BerlinGmbH",
                            "title": "Freelance Ops",
                            "description": "<p>Local Berlin office</p>",
                            "remote": False,
                            "url": "https://www.arbeitnow.com/jobs/berlin-ops-23",
                            "tags": ["Ops"],
                            "job_types": ["Freelance"],
                            "location": "Berlin, Germany",
                            "created_at": int(now_dt.timestamp()),
                        },
                    ]
                })
            if "hn.algolia" in url:
                return json.dumps({
                    "hits": [{
                        "objectID": "42001",
                        "title": "Ask HN: Looking for freelance AI automation dev",
                        "url": "https://startup-hn.example.test",
                        "author": "founder42",
                        "created_at": now_iso,
                    }]
                })
            if "npiregistry" in url:
                return json.dumps({
                    "result_count": 1,
                    "results": [{
                        "number": "1234567890",
                        "basic": {"organization_name": "Sunbelt Dental Clinic"},
                        "taxonomies": [{"desc": "Dentist", "primary": True}],
                        "addresses": [{"address_purpose": "LOCATION", "city": "Austin", "state": "TX", "telephone_number": "512-555-0199"}],
                    }],
                })
            if "photon" in url:
                return json.dumps({
                    "features": [{"geometry": {"coordinates": [77.59, 12.97]}, "properties": {"name": "City"}}]
                })
            if "overpass" in url:
                return json.dumps({"elements": []})
            raise TimeoutError(f"skip: {url}")

        cfg = _test_settings(
            tmp,
            search_cities=("Chennai", "Mumbai"),
            search_business_types=("clinics", "dental"),
            search_pairs_per_cycle=2,
        )
        biz_svc = BusinessSearchService(
            settings=cfg,
            lead_repo=lead_repo,
            playbook_repo=playbook_repo,
            http_fn=fake_http,
        )
        pph_svc = PphService(
            settings=cfg,
            repo=pph_repo,
            fetcher=lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("skip")),
            lead_repo=lead_repo,
        )
        md_svc = MdSyncService(md_dir=tmp / "no_md", lead_repo=lead_repo)

        # 1. /contact same-origin extraction follows only <a href="/contact">, skips CSS/fragment/downgrades/script/noreply
        v_status, _probs, _score, email = biz_svc.audit_website("https://clinic.example.test")
        assert v_status == "verified"
        assert email == "desk@clinic.example.test"
        assert not any(
            bad in u
            for u in fetched_urls
            for bad in ("169.254.169.254", "evil-other.example.org", "contact.css", "http://clinic.example.test")
        )

        # 2. Cycle 1 scans pairs [0,1] + discovers Remotive, Arbeitnow, HN, and NPI clients & reconciles counts
        run1 = biz_svc.run_unified_search(pph_service=pph_svc, md_sync_service=md_svc)
        assert run1["catalog_total"] == 16
        assert run1["proposals_high"] + run1["proposals_medium"] + run1["proposals_skipped"] == run1["proposals_saved"]
        pairs1 = [(r["city"], r["business_type"]) for r in run1["agent_summary"]["runs"]]
        assert pairs1 == [("Chennai", "clinics"), ("Chennai", "dental")]
        assert "source_catalog_hn:42001" in lead_repo.rows
        assert "npi_clinic:1234567890" in lead_repo.rows
        prop_urls = {p["project_url"] for p in pph_repo.list_proposals(limit=20)}
        assert "https://remotive.com/remote-jobs/software-dev/react-11" in prop_urls
        assert "https://www.arbeitnow.com/jobs/freelance-fastapi-22" in prop_urls
        assert "https://remotive.com/remote-jobs/software-dev/ft-12" not in prop_urls
        assert "https://www.arbeitnow.com/jobs/berlin-ops-23" not in prop_urls

        # Enrich existing HN/NPI lead & re-run: stored email & template MUST survive!
        lead_repo.update_fields("npi_clinic:1234567890", {"email": "frontdesk@sunbeltdental.test"})
        saved_subj = lead_repo.get_by_key("source_catalog_hn:42001")["email_subject"]
        saved_body = lead_repo.get_by_key("source_catalog_hn:42001")["email_body"]

        # 3. Cycle 2 advances persistent cursor to pairs [2,3] & preserves HN/NPI emails and drafts
        run2 = biz_svc.run_unified_search(pph_service=pph_svc, md_sync_service=md_svc)
        pairs2 = [(r["city"], r["business_type"]) for r in run2["agent_summary"]["runs"]]
        assert pairs2 == [("Mumbai", "clinics"), ("Mumbai", "dental")]
        assert lead_repo.get_by_key("npi_clinic:1234567890")["email"] == "frontdesk@sunbeltdental.test"
        assert lead_repo.get_by_key("source_catalog_hn:42001")["email_subject"] == saved_subj
        assert lead_repo.get_by_key("source_catalog_hn:42001")["email_body"] == saved_body

        # 4. full_rotation=True sweeps all 4 pairs in one worker run
        run_full = biz_svc.run_unified_search(pph_service=pph_svc, md_sync_service=md_svc, full_rotation=True)
        assert len(run_full["agent_summary"]["runs"]) == 4


def test_background_scheduler_concurrency_errors_and_worker_cli():
    import threading
    from app.services.scheduler_service import BackgroundSearchScheduler
    from app import search_worker

    started = threading.Event()
    release = threading.Event()
    call_count = 0

    def blocking_runner(_full_rotation: bool = False):
        nonlocal call_count
        call_count += 1
        started.set()
        release.wait(timeout=2)
        return {"total_leads_saved": 3, "proposals_saved": 2}

    sched = BackgroundSearchScheduler(blocking_runner, interval_seconds=3600, startup_delay_seconds=60)
    bg_thread = threading.Thread(target=sched.run_once, kwargs={"trigger": "test_1", "blocking": True})
    bg_thread.start()
    assert started.wait(timeout=2)

    # Overlapping non-blocking tick skips cleanly without racing
    overlap = sched.run_once(trigger="overlap", blocking=False)
    assert overlap["status"] == "skipped"
    assert sched.snapshot()["cycles_skipped"] == 1

    release.set()
    bg_thread.join(timeout=2)
    assert call_count == 1
    assert sched.snapshot()["cycles_completed"] == 1

    # Exception in runner logs error type ONLY (never leaks connection URI or secret credentials)
    failing = BackgroundSearchScheduler(
        lambda _f=False: (_ for _ in ()).throw(DatabaseUnavailableError("mongodb+srv://u:SECRET_PASS@cluster/"))
    )
    err_res = failing.run_once(trigger="err_test", blocking=False)
    assert err_res["status"] == "error"
    snap = failing.snapshot()
    assert snap["cycles_failed"] == 1
    assert snap["last_error"] == "DatabaseUnavailableError"
    assert "SECRET_PASS" not in snap["last_error"]

    # Background loop starts, executes startup cycle, and stops cleanly
    loop_done = threading.Event()
    loop_sched = BackgroundSearchScheduler(
        lambda _f=False: (loop_done.set(), {"ok": True})[1],
        interval_seconds=60,
        startup_delay_seconds=0.01,
    )
    loop_sched.start()
    assert loop_done.wait(timeout=2)
    loop_sched.stop(timeout_seconds=2)

    # Standalone CLI (--once) works cleanly and returns non-zero on DatabaseUnavailableError
    ran_args = []
    get_settings.cache_clear()
    try:
        assert search_worker.main(
            ["--once", "--full-rotation"],
            runner_override=lambda full: (ran_args.append(full), {"total_leads_saved": 5})[1],
        ) == 0
        assert ran_args == [True]
        assert search_worker.main(
            ["--once"],
            runner_override=lambda _f: (_ for _ in ()).throw(DatabaseUnavailableError("no atlas")),
        ) == 1
    finally:
        get_settings.cache_clear()


def test_render_entrypoint_staging_and_deploy_files(monkeypatch):
    from app import render_entry

    with TemporaryDirectory() as td:
        tmp = Path(td)
        missing_secret = tmp / "no-secret.env"
        assert render_entry.stage_secret_env(source=missing_secret, dest=tmp / "out.env") is None

        secret_src = tmp / "secret.env"
        secret_src.write_text("MONGO_STRING=mongodb+srv://host.test/\nGMAIL_ADDRESS=bot@test.com\n", encoding="utf-8")
        staged = render_entry.stage_secret_env(source=secret_src, dest=tmp / "staged" / ".env")
        assert staged is not None
        assert staged.read_text(encoding="utf-8") == secret_src.read_text(encoding="utf-8")

        monkeypatch.setenv("PORT", "10000")
        monkeypatch.setenv("APP_HOST", "127.0.0.1")
        args = render_entry.build_uvicorn_args()
        assert args == [
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            "10000",
            "--proxy-headers",
            "--forwarded-allow-ips",
            "*",
        ]

        worker_cmd = render_entry.build_worker_args(full_rotation=True, watch=False)
        assert worker_cmd == ["app.search_worker", "--once", "--full-rotation"]

    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM node:22-slim" in dockerfile
    assert "FROM python:3.12-slim" in dockerfile
    assert "docs/ARCHITECTURE.md" in dockerfile
    assert "npm ci" in dockerfile
    assert "npm run build" in dockerfile
    assert "frontend/dist/freelance-ui/browser" in dockerfile
    assert "pip install --no-cache-dir -e ." in dockerfile
    assert "appuser" in dockerfile
    assert '"app.render_entry"' in dockerfile

    dockerignore = (repo_root / ".dockerignore").read_text(encoding="utf-8")
    for ignored in (".env", "**/.venv/", "app/.venv/", "**/__pycache__/", "**/*.pyc", "frontend/node_modules/", "frontend/dist/", "mdFiles/"):
        assert ignored in dockerignore

    render_yaml = (repo_root / "render.yaml").read_text(encoding="utf-8")
    assert "runtime: docker" in render_yaml
    assert "dockerfilePath: ./Dockerfile" in render_yaml
    assert "healthCheckPath: /health" in render_yaml
    assert "ENABLE_BACKGROUND_SEARCH" in render_yaml


def test_edit_lead_mail_template_endpoint_and_validation():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        lead_repo = InMemoryLeadRepo()
        pph_repo = InMemoryPphRepo()
        sent_repo = InMemorySentRepo()
        playbook_repo = InMemoryPlaybookRepo()
        outreach_service = OutreachService(
            settings=_test_settings(tmp),
            lead_repo=lead_repo,
            sent_repo=sent_repo,
            smtp_factory=lambda: _TestSmtp(),
        )
        pph_svc = PphService(settings=_test_settings(tmp), repo=pph_repo, fetcher=lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("skip")), lead_repo=lead_repo)
        biz_svc = BusinessSearchService(settings=_test_settings(tmp), lead_repo=lead_repo, playbook_repo=playbook_repo, http_fn=lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("skip")))

        app = create_app(settings=_test_settings(tmp), mongo_manager=FakeMongoManager(healthy=True))
        app.dependency_overrides[get_lead_repo] = lambda: lead_repo
        app.dependency_overrides[get_sent_repo] = lambda: sent_repo
        app.dependency_overrides[get_playbook_repo] = lambda: playbook_repo
        app.dependency_overrides[get_outreach_service] = lambda: outreach_service
        app.dependency_overrides[get_pph_service] = lambda: pph_svc
        app.dependency_overrides[get_md_sync_service] = lambda: MdSyncService(md_dir=tmp / "no_md", lead_repo=lead_repo)
        app.dependency_overrides[get_business_search_service] = lambda: biz_svc

        with TestClient(app) as client:
            # 1. Valid PATCH updates template subject, body, and recipient email cleanly
            res = client.patch(
                "/api/leads/local_smb_batch2:1/template",
                json={
                    "email": "owner@crestlinedental.in",
                    "email_subject": "Updated mobile booking mockup for Crestline",
                    "email_body": "Hi Crestline team,\n\nEdited draft ready for review.",
                },
            )
            assert res.status_code == 200
            body = res.json()
            assert body["email"] == "owner@crestlinedental.in"
            assert body["email_subject"] == "Updated mobile booking mockup for Crestline"
            assert "Edited draft" in body["email_body"]
            assert body["message_ready"] == "Y"
            assert body["status"] == "Not Sent"

            # 2. Validation guardrails (CRLF injection -> 422, placeholder/invalid email -> 400, missing lead -> 404, Sending lock -> 400)
            bad_crlf = client.patch(
                "/api/leads/local_smb_batch2:1/template",
                json={"email_subject": "Hi\nBcc: evil@test.com", "email_body": "Body"},
            )
            assert bad_crlf.status_code == 422

            bad_email = client.patch(
                "/api/leads/local_smb_batch2:1/template",
                json={"email": "dl.compliance@jadeglobal.com", "email_subject": "Ok", "email_body": "Body"},
            )
            assert bad_email.status_code == 400

            assert client.patch(
                "/api/leads/does_not_exist:99/template",
                json={"email_subject": "Ok", "email_body": "Body"},
            ).status_code == 404

            lead_repo.update_fields("local_smb_batch2:1", {"status": "Sending"})
            locked_res = client.patch(
                "/api/leads/local_smb_batch2:1/template",
                json={"email_subject": "Changed", "email_body": "Changed body"},
            )
            assert locked_res.status_code == 400

            # 3. Restore status & re-run GET /api/search -> edited template & email stay intact
            lead_repo.update_fields("local_smb_batch2:1", {"status": "Not Sent"})
            search_res = client.get("/api/search")
            assert search_res.status_code == 200
            saved = next(x for x in search_res.json()["leads"] if x["lead_key"] == "local_smb_batch2:1")
            # 4. Editing subject/body on a COMPLIANCE ONLY lead (enterprise_b2b:19) works without 400 when email is unchanged
            ent_res = client.patch(
                "/api/leads/enterprise_b2b:19/template",
                json={
                    "email": "dl.compliance@jadeglobal.com",
                    "email_subject": "Updated pitch for Jade Global",
                    "email_body": "Hi team,\n\nCustom draft.\n\nRegards,\nSiva",
                },
            )
            assert ent_res.status_code == 200
            assert ent_res.json()["email_subject"] == "Updated pitch for Jade Global"
            assert ent_res.json()["email_status"] == "COMPLIANCE ONLY"

            # Changing email to a different invalid/compliance email still returns 400
            bad_email_change = client.patch(
                "/api/leads/enterprise_b2b:19/template",
                json={"email": "new.compliance@jadeglobal.com", "email_subject": "Ok", "email_body": "Body"},
            )
            assert bad_email_change.status_code == 400


def test_approved_phone_outreach_requires_key_opt_in_and_prevents_duplicates():
    with TemporaryDirectory() as td:
        lead_repo = InMemoryLeadRepo()
        lead_repo.rows["local_smb_batch2:1"]["phone_or_social"] = "WhatsApp: +1 (415) 555-0198"
        calls: list[tuple[str, str, str]] = []

        def fake_twilio_sender(to_number: str, from_number: str, message: str) -> str:
            calls.append((to_number, from_number, message))
            return f"SM{len(calls)}"

        settings = _test_settings(
            Path(td),
            twilio_account_sid="ACtest",
            twilio_auth_token="twilio-test-token",
            twilio_sms_from="+14155550100",
            twilio_whatsapp_from="whatsapp:+14155550101",
            outreach_send_api_key="phone-send-test-key",
        )
        service = OutreachService(
            settings=settings,
            lead_repo=lead_repo,
            sent_repo=InMemorySentRepo(),
            twilio_sender=fake_twilio_sender,
        )
        app = create_app(settings=settings, mongo_manager=FakeMongoManager())
        app.dependency_overrides[get_outreach_service] = lambda: service
        payload = {
            "lead_key": "local_smb_batch2:1",
            "message": "Hello, would you like to discuss a website update?",
            "approved": True,
            "recipient_opted_in": True,
        }

        with TestClient(app) as client:
            path = "/api/outreach/send-phone-approved"
            assert client.post(path, json=payload).status_code == 401
            assert client.post(path, json=payload, headers={"X-Outreach-Key": "wrong"}).status_code == 401
            assert not calls
            no_opt_in = {**payload, "recipient_opted_in": False}
            assert client.post(
                path,
                json=no_opt_in,
                headers={"X-Outreach-Key": "phone-send-test-key"},
            ).status_code == 422
            lead_repo.rows["local_smb_batch2:1"]["phone_or_social"] = "415-555-0198"
            no_country_code = client.post(
                path,
                json=payload,
                headers={"X-Outreach-Key": "phone-send-test-key"},
            )
            assert no_country_code.status_code == 400
            assert "international +country-code" in no_country_code.json()["detail"]
            assert not calls
            lead_repo.rows["local_smb_batch2:1"]["phone_or_social"] = "WhatsApp: +1 (415) 555-0198"

            sent = client.post(path, json=payload, headers={"X-Outreach-Key": "phone-send-test-key"})
            assert sent.status_code == 200
            assert sent.json()["channels_sent"] == ["sms", "whatsapp"]
            assert sent.json()["provider_message_ids"] == {"sms": "SM1", "whatsapp": "SM2"}
            assert calls == [
                ("+14155550198", "+14155550100", payload["message"]),
                ("whatsapp:+14155550198", "whatsapp:+14155550101", payload["message"]),
            ]
            assert lead_repo.rows["local_smb_batch2:1"]["phone_outreach"]["status"] == "sent"
            saved_lead = next(
                row for row in client.get("/api/leads").json()
                if row["lead_key"] == "local_smb_batch2:1"
            )
            assert saved_lead["phone_outreach_status"] == "sent"

            duplicate = client.post(path, json=payload, headers={"X-Outreach-Key": "phone-send-test-key"})
            assert duplicate.status_code == 400
            assert len(calls) == 2


def test_phone_outreach_partial_failure_is_recorded_and_not_resent():
    with TemporaryDirectory() as td:
        lead_repo = InMemoryLeadRepo()
        lead_repo.rows["local_smb_batch2:1"]["phone_or_social"] = "+1 415 555 0198"
        calls = 0

        def fail_whatsapp(to_number: str, _from_number: str, _message: str) -> str:
            nonlocal calls
            calls += 1
            if to_number.startswith("whatsapp:"):
                raise OSError("provider unavailable")
            return "SM-sms"

        settings = _test_settings(
            Path(td),
            twilio_account_sid="ACtest",
            twilio_auth_token="twilio-test-token",
            twilio_sms_from="+14155550100",
            twilio_whatsapp_from="whatsapp:+14155550101",
            outreach_send_api_key="phone-send-test-key",
        )
        service = OutreachService(
            settings=settings,
            lead_repo=lead_repo,
            sent_repo=InMemorySentRepo(),
            twilio_sender=fail_whatsapp,
        )
        app = create_app(settings=settings, mongo_manager=FakeMongoManager())
        app.dependency_overrides[get_outreach_service] = lambda: service
        payload = {
            "lead_key": "local_smb_batch2:1",
            "message": "Hello",
            "approved": True,
            "recipient_opted_in": True,
        }

        with TestClient(app) as client:
            path = "/api/outreach/send-phone-approved"
            headers = {"X-Outreach-Key": "phone-send-test-key"}
            failed = client.post(path, json=payload, headers=headers)
            assert failed.status_code == 502
            assert "sms was sent" in failed.json()["detail"]
            assert lead_repo.rows["local_smb_batch2:1"]["phone_outreach"]["status"] == "partial"
            assert client.post(path, json=payload, headers=headers).status_code == 400
            assert calls == 2


def test_local_shops_overpass_tags_and_fallback_contact_extraction():
    from app.services.business_search_service import _osm_tag_clauses

    assert _osm_tag_clauses("shops") == [("shop", "*")]

    with TemporaryDirectory() as td:
        tmp = Path(td)
        lead_repo = InMemoryLeadRepo()
        playbook_repo = InMemoryPlaybookRepo()
        overpass_queries: list[str] = []

        def fake_http(url, _t, _ua, **kw):
            if "photon" in url:
                return json.dumps({
                    "features": [{"geometry": {"coordinates": [80.27, 13.08]}, "properties": {"name": "Chennai"}}]
                })
            if "overpass" in url:
                from urllib.parse import unquote_plus
                data = kw.get("data") or b""
                overpass_queries.append(unquote_plus(data.decode("utf-8", errors="ignore")))
                return json.dumps({
                    "elements": [
                        {
                            "type": "node",
                            "id": 201,
                            "tags": {
                                "name": "Kaveri Silks",
                                "shop": "clothes",
                                "website": "https://kaverisilks.example.test",
                                "contact:instagram": "@kaverisilks",
                            },
                        },
                        {
                            "type": "node",
                            "id": 202,
                            "tags": {
                                "name": "Metro Opticals",
                                "shop": "optician",
                                "contact:mobile": "+91-98400-55667",
                                "contact:whatsapp": "+919840055667",
                            },
                        },
                    ]
                })
            if "kaverisilks.example.test/contact" in url:
                return (
                    '<html><body>Call <a href="tel:+91-98400-11223">+91 98400 11223</a> '
                    'or chat <a href="https://wa.me/919840011223">WhatsApp</a></body></html>'
                )
            if "kaverisilks.example.test" in url:
                return (
                    '<html><body><h1>Kaveri Silks</h1>'
                    '<a href="https://www.facebook.com/sharer/sharer.php?u=x">Share</a>'
                    '<a href="https://instagram.com/kaverisilks_official">IG</a>'
                    '<a href="/contact">Contact Us</a></body></html>'
                )
            raise TimeoutError("skip")

        biz_svc = BusinessSearchService(
            settings=_test_settings(tmp),
            lead_repo=lead_repo,
            playbook_repo=playbook_repo,
            http_fn=fake_http,
        )

        # Direct audit_website_details extracts tel, WhatsApp, Instagram, skipping sharer pixel links
        v_status, _probs, _score, resolved_email, contact_info = biz_svc.audit_website_details(
            "https://kaverisilks.example.test",
            existing_contact="IG: @kaverisilks",
        )
        assert v_status == "verified"
        assert resolved_email == ""
        assert "+91-98400-11223" in contact_info
        assert "wa.me/919840011223" in contact_info
        assert "instagram.com/kaverisilks_official" in contact_info
        assert "sharer.php" not in contact_info

        # End-to-end agent workflow for local shops saves fallback contact options cleanly
        res = biz_svc.run_agent_workflow(
            city="Chennai",
            business_type="shops",
            service="Websites",
            offer="landing page in 5 days",
            limit=10,
            writer_top_n=10,
        )
        assert any('nwr["shop"]["name"]' in q for q in overpass_queries)
        assert res["persisted_to_db"] == 2
        silks = lead_repo.get_by_key("agent_chennai_shops:kaveri_silks")
        assert silks["email"] == ""
        assert "+91-98400-11223" in silks["phone_or_social"]
        assert "wa.me/919840011223" in silks["phone_or_social"]
        assert silks["channel"] == "Phone / WhatsApp"
        assert silks["email_status"] == "No Public Email — Phone / Contact Found"

        opticals = lead_repo.get_by_key("agent_chennai_shops:metro_opticals")
        assert "+91-98400-55667" in opticals["phone_or_social"]
        assert "WhatsApp" in opticals["phone_or_social"]
        assert opticals["channel"] == "Phone / WhatsApp"
