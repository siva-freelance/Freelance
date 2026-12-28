from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
import pydantic
from pymongo.errors import PyMongoError
import pytest

from app.config.settings import Settings, get_settings
from app.controllers.api_controller import (
    get_lead_repo,
    get_playbook_repo,
    get_pph_repo,
    get_pph_service,
    get_sent_repo,
)
from app.controllers.web_controller import get_dashboard_repos
from app.main import create_app
from app.models.dtos import (
    JobScanRequestDTO,
    LeadCreateDTO,
    ManualProjectItemDTO,
    ManualProjectsImportRequestDTO,
)
from app.services.outreach_service import OutreachService, validate_recipient
from app.services.pph_service import PphService
from app.views.serializers import serialize_lead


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
            raise PyMongoError("atlas unreachable")
        return self

    def ensure_indexes(self) -> None:
        pass

    def ping(self) -> bool:
        if self.fail_pymongo:
            raise PyMongoError("atlas unreachable")
        if not self.healthy:
            raise ValueError("disconnected")
        return True

    def close(self) -> None:
        self.closed = True

    def __getitem__(self, _name: str):
        return _FakeCol(0)


class InMemoryLeadRepo:
    """In-memory mirror of LeadRepository matching $set + $setOnInsert & atomic claim."""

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
            items = [i for i in items if isinstance(i.get("email"), str) and i.get("email")]
        return items[:limit]

    def get_by_key(self, lead_key: str):
        return self.rows.get(lead_key)

    def find_ready_to_send(self, batch: str):
        return [
            d for d in self.rows.values()
            if d.get("batch") == batch
            and isinstance(d.get("email"), str) and d.get("email")
            and isinstance(d.get("email_body"), str) and d.get("email_body")
            and isinstance(d.get("email_subject"), str) and d.get("email_subject")
            and d.get("status") == "Not Sent"
        ]

    def claim_for_send(self, lead_key: str):
        row = self.rows.get(lead_key)
        if row and row.get("status") == "Not Sent":
            row["status"] = "Sending"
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
    def list_all(self):
        return [{"playbook_key": "local_closer_and_followups", "rows": [["How much?", "₹8,000–15,000"]]}]


def _test_settings(tmp_path: Path) -> Settings:
    return Settings(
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
    )


def test_toml_and_env_settings_loading_and_secret_repr(monkeypatch):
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
        assert "p%40ss%23word" not in repr(cfg)
        get_settings.cache_clear()


def test_validate_recipient_and_xss_url_guardrails():
    assert validate_recipient("ok@example.com")[0] is True
    assert validate_recipient("dl.compliance@jadeglobal.com")[0] is False
    assert validate_recipient("sbdfintess1@gmail.com")[0] is False
    assert validate_recipient("(use form / LinkedIn)")[0] is False
    assert validate_recipient("bad\r\n@example.com")[0] is False

    # Reject javascript: / data: XSS links in DTOs and strip in serializer
    with pytest.raises(pydantic.ValidationError):
        LeadCreateDTO(batch="b", name="Bad", website_or_link="javascript:alert(1)")
    with pytest.raises(pydantic.ValidationError):
        LeadCreateDTO(batch="b", name="Bad", email_subject="Line1\nBcc: evil@example.com")
    cleaned = serialize_lead({"lead_key": "k:1", "batch": "b", "name": "X", "website_or_link": "javascript:alert(1)", "problems": "single string"})
    assert cleaned["website_or_link"] == ""
    assert cleaned["problems"] == ["single string"]


def test_pph_skips_malformed_items_and_rejects_xss_links():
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
                            "client": {"country": "United Kingdom", "city": "London"},
                            "item_type": "job",
                            "project_type": "fixed_price",
                            "open": True,
                            "title": "   ",  # malformed empty title should skip, not crash scan
                            "proj_desc": "Bad row",
                            "posted_dt": today,
                            "url": "https://example.test/job/bad",
                        }
                    },
                }
            }
        }
        fake_html = f"<script>window.PPHReact.initialState={json.dumps(payload)};</script>"
        svc = PphService(settings=_test_settings(tmp), repo=repo, fetcher=lambda _u, _t, _a: fake_html)
        summary = svc.scan_and_store(JobScanRequestDTO(source="peopleperhour"))
        assert summary.scanned_eligible == 1
        assert summary.uk_count == 1
        assert summary.proposals_high == 1
        assert list(tmp.glob("*.csv")) == []


def test_twine_multi_source_scan_preserves_proposal_status_and_handles_partial_failures():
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
          <a href="javascript:alert(1)">XSS link job</a>
          <span>Posted today</span>
          <span>London, United Kingdom</span>
          <p>Freelance contract £500.</p>
        </article>
        """

        def fake_fetcher(url, _t, _a):
            if "twine" in url:
                return twine_html
            return f"<script>window.PPHReact.initialState={json.dumps(pph_payload)};</script>"

        svc = PphService(settings=_test_settings(tmp), repo=repo, fetcher=fake_fetcher)
        summary = svc.scan_and_store(JobScanRequestDTO(source="all"))
        assert summary.scanned_eligible == 2
        assert len(svc.list_proposals(source="Twine")) == 1

        # Simulate manual status transition ("submitted") and verify re-scan preserves it
        repo.proposals["https://example.test/pph/1"]["status"] = "submitted"
        svc.scan_and_store(JobScanRequestDTO(source="peopleperhour"))
        assert repo.proposals["https://example.test/pph/1"]["status"] == "submitted"

        # Partial failure: Twine errors out, PeoplePerHour still succeeds
        def failing_twine(url, _t, _a):
            if "twine" in url:
                raise TimeoutError("Twine timed out")
            return f"<script>window.PPHReact.initialState={json.dumps(pph_payload)};</script>"

        partial = PphService(settings=_test_settings(tmp), repo=InMemoryPphRepo(), fetcher=failing_twine).scan_and_store(
            JobScanRequestDTO(source="all")
        )
        assert partial.scanned_eligible == 1
        assert {s.source: s.status for s in partial.sources} == {"PeoplePerHour": "ok", "Twine": "error"}


def test_manual_dto_normalization_and_validation():
    recent_date = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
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
                    posted_at=recent_date,
                    project_url="HTTPS://example.test/upwork/1",
                    description="Responsive landing page with React and Next.js.",
                ),
                ManualProjectItemDTO(
                    source="Fiverr",
                    country="Great Britain",
                    title="Full-time permanent dev",
                    project_type="contract",
                    posted_at=recent_date,
                    project_url="https://example.test/fiverr/2",
                    description="Full-time salaried role.",
                ),
                ManualProjectItemDTO(
                    country="USA",
                    title="US-only project filtered out",
                    project_type="hourly",
                    posted_at=recent_date,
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

        with pytest.raises(pydantic.ValidationError):
            ManualProjectItemDTO(
                country="UK",
                title="Bad URL",
                project_type="hourly",
                posted_at=recent_date,
                project_url="javascript:alert(1)",
            )
        with pytest.raises(pydantic.ValidationError):
            JobScanRequestDTO(source="all", unknown_field="nope")


def test_outreach_atomic_send_bounce_exclusion_and_followups():
    class FakeSmtp:
        def __init__(self):
            self.sent = []
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def login(self, user, pwd):
            pass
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
                return "OK", [b"1 2 3"]
            mid = self.target_mid_fn()
            future_dt = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%a, %d %b %Y %H:%M:%S +0000")
            past_dt = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%a, %d %b %Y %H:%M:%S +0000")
            bounce_raw = (
                f"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n"
                f"Subject: Delivery Status Notification (Failure)\r\n"
                f"Date: {future_dt}\r\nIn-Reply-To: {mid}\r\n\r\n"
            ).encode("utf-8")
            stale_raw = (
                f"From: old@example.com\r\nSubject: Old reply\r\n"
                f"Date: {past_dt}\r\nIn-Reply-To: {mid}\r\n\r\n"
            ).encode("utf-8")
            real_raw = (
                f"From: client@example.com\r\nSubject: Re: Quick note\r\n"
                f"Date: {future_dt}\r\nIn-Reply-To: {mid}\r\n\r\n"
            ).encode("utf-8")
            return "OK", [(b"1", bounce_raw), (b"2", stale_raw), (b"3", real_raw)]

    with TemporaryDirectory() as td:
        lead_repo = InMemoryLeadRepo()
        # Add malformed null-body row to ensure batch skips safely instead of crashing
        lead_repo.rows["local_smb_batch2:99"] = {
            "lead_key": "local_smb_batch2:99",
            "batch": "local_smb_batch2",
            "rank": 99,
            "name": "Null Body Co",
            "email": "ok@example.com",
            "email_subject": None,
            "email_body": None,
            "status": "Not Sent",
        }
        sent_repo = InMemorySentRepo()
        # Add naive old sent_mail record (5 days ago) to test mixed naive/aware timestamps + followups
        naive_old = (datetime.now(timezone.utc) - timedelta(days=5)).replace(tzinfo=None).isoformat()
        sent_repo.record_sent({
            "message_id": "<old-naive@Siva>",
            "lead_key": "old:1",
            "recipient": "old@example.com",
            "subject": "Followup test",
            "sent_at": naive_old,
            "replied_at": None,
        })

        fake_smtp = FakeSmtp()
        svc = OutreachService(
            settings=_test_settings(Path(td)),
            lead_repo=lead_repo,
            sent_repo=sent_repo,
            smtp_factory=lambda: fake_smtp,
            imap_factory=lambda: FakeImap(lambda: lead_repo.get_by_key("local_smb_batch2:1")["message_id"]),
        )

        # Followups includes the 5-day-old unreplied message
        due = svc.list_due_followups(after_days=3)
        assert due["due_count"] == 1
        assert due["items"][0]["recipient"] == "old@example.com"

        # Send succeeds, skips compliance & null-body rows, and prevents double-send
        real_res = svc.send_batch("local_smb_batch2", dry_run=False, signature="Siva")
        assert real_res["sent_count"] == 1
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Sent"
        second_res = svc.send_batch("local_smb_batch2", dry_run=False, signature="Siva")
        assert second_res["sent_count"] == 0

        # Bounce DSN does NOT mark <old-naive@Siva> or double-count; real reply marks Replied
        rep_res = svc.check_replies()
        assert rep_res["bounces_seen"] == 1
        assert rep_res["new_replies_found"] == 1
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Replied"

        # Call Booked status is never downgraded by subsequent check_replies
        lead_repo.update_fields("local_smb_batch2:1", {"status": "Call Booked"})
        sent_repo.records[lead_repo.get_by_key("local_smb_batch2:1")["message_id"]]["replied_at"] = None
        svc.check_replies()
        assert lead_repo.get_by_key("local_smb_batch2:1")["status"] == "Call Booked"


def test_fastapi_mvc_endpoints_status_preservation_and_degraded_paths():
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

        app = create_app(settings=_test_settings(tmp), mongo_manager=FakeMongoManager(healthy=True))
        app.dependency_overrides[get_lead_repo] = lambda: lead_repo
        app.dependency_overrides[get_pph_repo] = lambda: pph_repo
        app.dependency_overrides[get_sent_repo] = lambda: sent_repo
        app.dependency_overrides[get_playbook_repo] = lambda: playbook_repo
        app.dependency_overrides[get_pph_service] = lambda: PphService(
            settings=_test_settings(tmp),
            repo=pph_repo,
            fetcher=lambda _u, _t, _a: scan_html,
        )
        app.dependency_overrides[get_dashboard_repos] = lambda: (lead_repo, pph_repo, sent_repo, "")

        with TestClient(app) as client:
            assert client.get("/health").json()["status"] == "ok"
            assert "Crestline Dental" in client.get("/").text

            # sync-md imports lead; status stays preserved across subsequent syncs
            assert client.post("/api/leads/sync-md").json()["files_loaded"]["leads-batch3-2026-12-28.md"] == 1
            assert client.patch("/api/leads/local_smb_batch3:1/status", json={"status": "Sent"}).status_code == 200
            client.post("/api/leads/sync-md")
            assert lead_repo.get_by_key("local_smb_batch3:1")["status"] == "Sent"

            # Missing lead returns 404
            assert client.patch("/api/leads/does_not_exist:1/status", json={"status": "Sent"}).status_code == 404

            # Lead with slash in key works via :path and POST preserves existing Sent status
            r_c = client.post("/api/leads", json={"batch": "custom", "lead_key": "custom/with/slash", "name": "Demo"})
            assert r_c.status_code == 201
            assert client.patch("/api/leads/custom_with_slash/status", json={"status": "Call Booked"}).status_code == 200
            client.post("/api/leads", json={"batch": "custom", "lead_key": "custom/with/slash", "name": "Demo Updated"})
            assert lead_repo.get_by_key("custom_with_slash")["status"] == "Call Booked"

            # All 16 discovery sources listed
            sources = client.get("/api/sources").json()
            assert len(sources) == 16
            assert {"PeoplePerHour", "Twine", "Fiverr", "Upwork", "Workana"} <= {s["name"] for s in sources}

            # HTTP scan & manual import endpoints
            r_scan = client.post("/api/jobs/scan", json={"source": "peopleperhour", "country": "uk", "days": 30})
            assert r_scan.status_code == 200
            assert r_scan.json()["scanned_eligible"] == 1

            r_imp = client.post(
                "/api/jobs/import",
                json={
                    "default_source": "Contra",
                    "country": "both",
                    "days": 30,
                    "items": [{
                        "country": "UK",
                        "title": "Build clinic website",
                        "project_type": "fixed price",
                        "budget": "GBP 500",
                        "posted_at": recent_date,
                        "project_url": "https://example.test/contra/1",
                        "description": "Booking site in Next.js",
                    }],
                },
            )
            assert r_imp.status_code == 200
            assert r_imp.json()["eligible_saved"] == 1

            assert client.get("/api/outreach/followups?after_days=3").status_code == 200
            assert client.get("/api/outreach/sent").status_code == 200
            assert client.get("/api/playbooks").status_code == 200

        # Degraded Mongo health & dashboard rendering + 503 JSON on API routes
        bad_app = create_app(settings=_test_settings(tmp), mongo_manager=FakeMongoManager(healthy=False, fail_pymongo=True))
        with TestClient(bad_app) as bad_client:
            h_bad = bad_client.get("/health")
            assert h_bad.status_code == 200
            assert h_bad.json()["status"] == "degraded"
            assert h_bad.json()["mongo_connected"] is False

            home_bad = bad_client.get("/")
            assert home_bad.status_code == 200
            assert "Database unavailable" in home_bad.text

            api_bad = bad_client.get("/api/leads")
            assert api_bad.status_code == 503
