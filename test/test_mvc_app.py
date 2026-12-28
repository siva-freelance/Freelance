from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from app.config.settings import Settings, get_settings
from app.controllers.api_controller import (
    get_lead_repo,
    get_playbook_repo,
    get_pph_repo,
    get_pph_service,
    get_sent_repo,
)
from app.main import create_app
from app.models.dtos import JobScanRequestDTO, ManualProjectItemDTO, ManualProjectsImportRequestDTO, ProjectListingDTO
from app.services.outreach_service import OutreachService, validate_recipient
from app.services.pph_service import PphService, check_listing_eligibility


class FakeMongoManager:
    def __init__(self, healthy: bool = True) -> None:
        self.healthy = healthy
        self.closed = False

    def connect(self):
        return self

    def ensure_indexes(self) -> None:
        pass

    def ping(self) -> bool:
        if not self.healthy:
            raise ValueError("disconnected")
        return True

    def close(self) -> None:
        self.closed = True

    def __getitem__(self, name: str):
        return _EmptyCollection()


class _EmptyCollection:
    def count_documents(self, _query) -> int:
        return 0


class InMemoryLeadRepo:
    def __init__(self) -> None:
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
            items = [i for i in items if i.get("email")]
        return items[:limit]

    def get_by_key(self, lead_key: str):
        return self.rows.get(lead_key)

    def find_ready_to_send(self, batch: str):
        return [
            d for d in self.rows.values()
            if d.get("batch") == batch and d.get("email") and d.get("email_body") and d.get("status") == "Not Sent"
        ]

    def upsert_many(self, docs: list[dict]) -> int:
        for d in docs:
            self.rows[d["lead_key"]] = d
        return len(docs)

    def upsert_one(self, doc: dict) -> dict:
        self.rows[doc["lead_key"]] = doc
        return doc

    def update_fields(self, lead_key: str, fields: dict):
        if lead_key not in self.rows:
            return None
        self.rows[lead_key].update(fields)
        return self.rows[lead_key]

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
            self.projects[p["project_url"]] = {**p, "last_seen_at": timestamp}
        return len(projects)

    def upsert_proposals(self, proposals: list[dict], timestamp: str) -> int:
        for p in proposals:
            self.proposals[p["project_url"]] = {**p, "updated_at": timestamp}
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
    def list_all(self):
        return [{"playbook_key": "local_closer_and_followups", "rows": [["How much?", "₹8,000–15,000"]]}]


def _test_settings(tmp_path: Path) -> Settings:
    return Settings(
        app_name="Test Outreach App",
        app_version="0.1.0",
        app_env="test",
        app_host="127.0.0.1",
        app_port=8000,
        mongo_uri="mongodb://localhost:27017",
        mongo_db_name="freelance_outreach_test",
        mongo_server_selection_timeout_ms=1000,
        mongo_socket_timeout_ms=1000,
        gmail_address="siva.freelance2272@gmail.com",
        gmail_app_password="abcdefghijklmnop",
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
    )


def test_toml_and_env_settings_loading(monkeypatch):
    for k in (
        "MONGO_STRING", "MONGO_USER", "MONGO_PASSWORD", "MONGO_DB_NAME",
        "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "OUTREACH_SIGNATURE",
        "SMTP_SEND_DELAY_SECONDS", "APP_ENV", "APP_HOST", "APP_PORT",
    ):
        monkeypatch.delenv(k, raising=False)
    with TemporaryDirectory() as td:
        tmp = Path(td)
        pyproject = tmp / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "demo"\nversion = "9.9.9"\n'
            '[tool.freelance_app]\ntitle = "Demo App"\nmongo_db_name = "demo_db"\n',
            encoding="utf-8",
        )
        env_file = tmp / ".env"
        env_file.write_text(
            "MONGO_STRING=mongodb+srv://cluster.example.net/?appName=Cluster0\n"
            "MONGO_USER=user@name\n"
            "MONGO_PASSWORD=p@ss#word\n",
            encoding="utf-8",
        )
        get_settings.cache_clear()
        cfg = get_settings(pyproject_path=pyproject, env_path=env_file)
        assert cfg.app_name == "Demo App"
        assert cfg.app_version == "9.9.9"
        assert cfg.mongo_db_name == "demo_db"
        assert "user%40name:p%40ss%23word@cluster.example.net" in cfg.mongo_uri
        get_settings.cache_clear()


def test_validate_recipient_guardrails():
    assert validate_recipient("ok@example.com")[0] is True
    assert validate_recipient("dl.compliance@jadeglobal.com")[0] is False
    assert validate_recipient("sbdfintess1@gmail.com")[0] is False
    assert validate_recipient("(use form / LinkedIn)")[0] is False


def test_pph_service_scans_and_persists_to_repo_without_csv():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        repo = InMemoryPphRepo()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        payload = {
            "entities": {
                "projects": {
                    "1": {
                        "attributes": {
                            "client": {"country": "United Kingdom", "city": "London"},
                            "item_type": "job",
                            "project_type": "fixed_price",
                            "open": True,
                            "title": "Next.js E-commerce Build",
                            "proj_desc": "Build responsive Next.js TypeScript Supabase store.",
                            "posted_dt": today,
                            "budget": 1500,
                            "currency": "USD",
                            "proposalCount": 20,
                            "url": "https://example.test/job/1",
                        }
                    },
                    "2": {
                        "attributes": {
                            "client": {"country": "United States", "city": "Austin"},
                            "item_type": "job",
                            "project_type": "fixed_price",
                            "open": True,
                            "title": "Full-time developer wanted",
                            "proj_desc": "Permanent W-2 role.",
                            "posted_dt": today,
                            "budget": 5000,
                            "currency": "USD",
                            "proposalCount": 5,
                            "url": "https://example.test/job/2",
                        }
                    },
                }
            }
        }
        fake_html = f"<script>window.PPHReact.initialState={json.dumps(payload)};</script>"
        svc = PphService(
            settings=_test_settings(tmp),
            repo=repo,
            fetcher=lambda _u, _t, _a: fake_html,
        )
        summary = svc.scan_and_store(JobScanRequestDTO(source="peopleperhour"))
        assert summary.scanned_eligible == 1
        assert summary.uk_count == 1
        assert summary.proposals_high == 1
        assert list(tmp.glob("*.csv")) == []


def test_twine_multi_source_scan_and_partial_failure_resilience():
    with TemporaryDirectory() as td:
        tmp = Path(td)
        repo = InMemoryPphRepo()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        pph_payload = {
            "entities": {
                "projects": {
                    "1": {
                        "attributes": {
                            "client": {"country": "United States", "city": "Austin"},
                            "item_type": "job",
                            "project_type": "fixed_price",
                            "open": True,
                            "title": "Build Python API",
                            "proj_desc": "FastAPI backend sprint.",
                            "posted_dt": today,
                            "budget": 900,
                            "currency": "USD",
                            "proposalCount": 12,
                            "url": "https://example.test/pph/1",
                        }
                    }
                }
            }
        }
        twine_html = """
        <article data-job-id="1">
          <a href="/jobs/uk-booking">Build a booking website</a>
          <span>Posted 2 days ago</span>
          <span>London, United Kingdom</span>
          <p>Freelance contract £500 to build booking flow.</p>
        </article>
        <article data-job-id="2">
          <a href="/jobs/us-fte">Full-time staff engineer</a>
          <span>Posted today</span>
          <span>New York, United States</span>
          <p>Full-time position on a contract basis.</p>
        </article>
        """

        def fake_fetcher(url, _t, _a):
            if "twine" in url:
                return twine_html
            return f"<script>window.PPHReact.initialState={json.dumps(pph_payload)};</script>"

        svc = PphService(settings=_test_settings(tmp), repo=repo, fetcher=fake_fetcher)
        summary = svc.scan_and_store(JobScanRequestDTO(source="all"))
        assert summary.scanned_eligible == 2
        assert summary.uk_count == 1
        assert summary.us_count == 1
        assert len(svc.list_proposals(source="Twine")) == 1
        assert len(svc.list_proposals(source="PeoplePerHour")) == 1

        # Partial failure: Twine errors out, PeoplePerHour still succeeds
        def failing_twine_fetcher(url, _t, _a):
            if "twine" in url:
                raise RuntimeError("Twine temporarily down")
            return f"<script>window.PPHReact.initialState={json.dumps(pph_payload)};</script>"

        svc_partial = PphService(settings=_test_settings(tmp), repo=InMemoryPphRepo(), fetcher=failing_twine_fetcher)
        partial = svc_partial.scan_and_store(JobScanRequestDTO(source="all"))
        assert partial.scanned_eligible == 1
        statuses = {s.source: s.status for s in partial.sources}
        assert statuses == {"PeoplePerHour": "ok", "Twine": "error"}


def test_manual_dto_normalization_and_validation():
    with TemporaryDirectory() as td:
        repo = InMemoryPphRepo()
        svc = PphService(settings=_test_settings(Path(td)), repo=repo)
        req = ManualProjectsImportRequestDTO(
            default_source="Upwork",
            country="uk",
            days=30,
            items=[
                ManualProjectItemDTO(
                    country="UK",
                    city="Manchester",
                    title="Build booking landing page",
                    project_type="fixed price",
                    budget="GBP 600",
                    posted_at="2026-12-20",
                    project_url="https://example.test/upwork/1",
                    description="Responsive landing page with React and Next.js.",
                ),
                ManualProjectItemDTO(
                    source="Fiverr",
                    country="Great Britain",
                    title="Full-time permanent dev",
                    project_type="contract",
                    posted_at="2026-12-20",
                    project_url="https://example.test/fiverr/2",
                    description="Full-time salaried role.",
                ),
                ManualProjectItemDTO(
                    country="USA",
                    title="US-only project filtered out",
                    project_type="hourly",
                    posted_at="2026-12-20",
                    project_url="https://example.test/upwork/3",
                    description="Should be rejected when country=uk.",
                ),
            ],
        )
        res = svc.import_manual_projects(req)
        assert res.submitted == 3
        assert res.eligible_saved == 1
        assert res.rejected_count == 2
        saved = repo.list_proposals(source="Upwork", country="United Kingdom")
        assert len(saved) == 1
        assert saved[0]["project_type"] == "fixed_price"
        assert saved[0]["country"] == "United Kingdom"

        # Strict DTO forbids extra undeclared fields & non-HTTP URLs
        import pydantic
        import pytest
        with pytest.raises(pydantic.ValidationError):
            ManualProjectItemDTO(
                country="UK",
                title="Bad URL",
                project_type="hourly",
                posted_at="2026-12-20",
                project_url="ftp://example.test/1",
            )
        with pytest.raises(pydantic.ValidationError):
            JobScanRequestDTO(source="all", unknown_field="nope")


def test_outreach_send_and_imap_reply_check():
    class FakeSmtp:
        def __init__(self):
            self.sent = []
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def login(self, user, pwd):
            self.user = user
        def send_message(self, msg):
            self.sent.append(msg)

    class FakeImap:
        def __init__(self, target_mid_fn):
            self.target_mid_fn = target_mid_fn
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def login(self, u, p):
            pass
        def select(self, box, readonly=True):
            pass
        def uid(self, cmd, *args):
            if cmd == "search":
                return "OK", [b"1"]
            mid = self.target_mid_fn()
            future_date = "Tue, 29 Dec 2099 10:00:00 +0000"
            raw = (
                f"From: client@example.com\r\n"
                f"Subject: Re: Quick note\r\n"
                f"Date: {future_date}\r\n"
                f"In-Reply-To: {mid}\r\n\r\n"
            ).encode("utf-8")
            return "OK", [(b"1 (BODY[HEADER]", raw)]

    with TemporaryDirectory() as td:
        lead_repo = InMemoryLeadRepo()
        sent_repo = InMemorySentRepo()
        fake_smtp = FakeSmtp()

        svc = OutreachService(
            settings=_test_settings(Path(td)),
            lead_repo=lead_repo,
            sent_repo=sent_repo,
            smtp_factory=lambda: fake_smtp,
            imap_factory=lambda: FakeImap(lambda: next(iter(sent_repo.records.keys()))),
        )

        # Compliance email is blocked cleanly
        skip_res = svc.send_batch("enterprise_b2b", dry_run=False)
        assert skip_res["sent_count"] == 0
        assert skip_res["skipped_count"] == 1

        # Dry run replaces signature without sending
        dry_res = svc.send_batch("local_smb_batch2", dry_run=True, signature="Siva")
        assert dry_res["sent_count"] == 0
        assert dry_res["items"][0]["action"] == "dry_run"

        # Real send updates Mongo repos
        real_res = svc.send_batch("local_smb_batch2", dry_run=False, signature="Siva")
        assert real_res["sent_count"] == 1
        assert len(fake_smtp.sent) == 1
        assert "Siva" in fake_smtp.sent[0].get_content()
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Sent"

        # IMAP check marks Sent -> Replied
        rep_res = svc.check_replies()
        assert rep_res["new_replies_found"] == 1
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Replied"


def test_fastapi_mvc_endpoints_and_html_view():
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

        app = create_app(settings=_test_settings(tmp), mongo_manager=FakeMongoManager(healthy=True))
        app.dependency_overrides[get_lead_repo] = lambda: lead_repo
        app.dependency_overrides[get_pph_repo] = lambda: pph_repo
        app.dependency_overrides[get_sent_repo] = lambda: sent_repo
        app.dependency_overrides[get_playbook_repo] = lambda: playbook_repo

        with TestClient(app) as client:
            r_health = client.get("/health")
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"
            assert "X-Request-ID" in r_health.headers

            r_home = client.get("/")
            assert r_home.status_code == 200
            assert "Crestline Dental" in r_home.text

            r_leads = client.get("/api/leads", params={"batch": "local_smb_batch2"})
            assert r_leads.status_code == 200
            assert len(r_leads.json()) == 1

            r_create = client.post(
                "/api/leads",
                json={"batch": "custom", "name": "Demo Cafe", "email": "cafe@example.com"},
            )
            assert r_create.status_code == 201
            created_key = r_create.json()["lead_key"]

            r_patch = client.patch(
                f"/api/leads/{created_key}/status",
                json={"status": "Call Booked", "reply_notes": "Confirmed 4pm"},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["status"] == "Call Booked"

            r_dry = client.post("/api/outreach/send", json={"batch": "local_smb_batch2", "dry_run": True})
            assert r_dry.status_code == 200
            assert r_dry.json()["items"][0]["action"] == "dry_run"

            r_sync = client.post("/api/leads/sync-md")
            assert r_sync.status_code == 200
            assert r_sync.json()["files_loaded"]["leads-batch3-2026-12-28.md"] == 1

            r_pb = client.get("/api/playbooks")
            assert r_pb.status_code == 200
            assert r_pb.json()[0]["playbook_key"] == "local_closer_and_followups"

            r_src = client.get("/api/sources")
            assert r_src.status_code == 200
            assert any(s["name"] == "Twine" and s["mode"] == "automatic" for s in r_src.json())

            r_imp = client.post(
                "/api/jobs/import",
                json={
                    "default_source": "Contra",
                    "country": "both",
                    "days": 30,
                    "items": [
                        {
                            "country": "UK",
                            "title": "Build clinic website",
                            "project_type": "fixed price",
                            "budget": "GBP 500",
                            "posted_at": "2026-12-22",
                            "project_url": "https://example.test/contra/1",
                            "description": "Booking site in Next.js",
                        }
                    ],
                },
            )
            assert r_imp.status_code == 200
            assert r_imp.json()["eligible_saved"] == 1

            r_props = client.get("/api/jobs/proposals", params={"source": "Contra", "country": "UK"})
            assert r_props.status_code == 200
            assert len(r_props.json()) == 1
            assert r_props.json()[0]["country"] == "United Kingdom"
