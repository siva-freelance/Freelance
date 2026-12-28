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
        self.rows[lead_key].update(fields)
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
