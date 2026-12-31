"""MongoDB repositories encapsulating all database reads and atomic/idempotent writes."""

from datetime import datetime, timezone
from typing import Any
from pymongo import ReturnDocument, UpdateOne
from pymongo.database import Database


class LeadRepository:
    """Persistence operations for the `leads` collection."""

    def __init__(self, db: Database) -> None:
        self._col = db["leads"]

    def list_leads(
        self,
        batch: str | None = None,
        status: str | None = None,
        has_email: bool | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {}
        if batch:
            query["batch"] = batch
        if status:
            query["status"] = status
        if has_email is True:
            query["email"] = {"$type": "string", "$ne": ""}
        elif has_email is False:
            query["$or"] = [{"email": ""}, {"email": None}, {"email": {"$exists": False}}]
        cursor = self._col.find(query, {"_id": 0}).sort([("batch", 1), ("rank", 1)]).limit(limit)
        return list(cursor)

    def get_by_key(self, lead_key: str) -> dict[str, Any] | None:
        return self._col.find_one({"lead_key": lead_key}, {"_id": 0})

    def get_statuses_by_keys(self, lead_keys: list[str]) -> dict[str, str]:
        """Batch-fetch current workflow statuses for multiple lead_keys in one query."""
        cleaned = [k for k in dict.fromkeys(lead_keys) if k]
        if not cleaned:
            return {}
        cursor = self._col.find({"lead_key": {"$in": cleaned}}, {"_id": 0, "lead_key": 1, "status": 1})
        return {
            row["lead_key"]: str(row.get("status") or "Not Sent")
            for row in cursor
            if row.get("lead_key")
        }

    def find_ready_to_send(self, batch: str | None = None) -> list[dict[str, Any]]:
        """Find Not Sent leads with non-empty email, subject, and body (optionally scoped to one batch)."""
        query: dict[str, Any] = {
            "email": {"$type": "string", "$ne": ""},
            "email_body": {"$type": "string", "$ne": ""},
            "email_subject": {"$type": "string", "$ne": ""},
            "status": "Not Sent",
        }
        if batch:
            query["batch"] = batch
        return list(self._col.find(query, {"_id": 0}).sort([("batch", 1), ("rank", 1)]))

    def claim_for_send(self, lead_key: str, pending_fields: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Atomically transition a lead from Not Sent -> Sending to prevent duplicate sends."""
        updates: dict[str, Any] = {"status": "Sending"}
        if pending_fields:
            updates.update(pending_fields)
        return self._col.find_one_and_update(
            {"lead_key": lead_key, "status": "Not Sent"},
            {"$set": updates},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )

    def claim_for_phone_outreach(self, lead_key: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        """Atomically claim one lead's first phone-outreach attempt."""
        return self._col.find_one_and_update(
            {
                "lead_key": lead_key,
                "phone_outreach.status": {"$exists": False},
            },
            {"$set": fields},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )

    @staticmethod
    def _split_upsert_doc(doc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        mutable = dict(doc)
        initial_status = mutable.pop("status", "Not Sent")
        initial_next_step = mutable.pop("next_step", "")
        on_insert: dict[str, Any] = {"status": initial_status}
        if initial_next_step:
            on_insert["next_step"] = initial_next_step
        return mutable, on_insert

    def upsert_many(self, docs: list[dict[str, Any]]) -> int:
        """Upsert lead profiles while preserving workflow status/next_step on existing records."""
        if not docs:
            return 0
        ops = []
        for doc in docs:
            mutable, on_insert = self._split_upsert_doc(doc)
            ops.append(
                UpdateOne(
                    {"lead_key": doc["lead_key"]},
                    {"$set": mutable, "$setOnInsert": on_insert},
                    upsert=True,
                )
            )
        res = self._col.bulk_write(ops)
        return res.upserted_count + res.matched_count

    def upsert_one(self, doc: dict[str, Any]) -> dict[str, Any]:
        """Upsert one lead while preserving existing workflow status/next_step."""
        mutable, on_insert = self._split_upsert_doc(doc)
        self._col.update_one(
            {"lead_key": doc["lead_key"]},
            {"$set": mutable, "$setOnInsert": on_insert},
            upsert=True,
        )
        return self.get_by_key(doc["lead_key"]) or doc

    def update_fields(self, lead_key: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        res = self._col.update_one({"lead_key": lead_key}, {"$set": fields})
        if res.matched_count == 0:
            return None
        return self.get_by_key(lead_key)

    def mark_replied_if_sent(self, lead_key: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        """Mark lead Replied only if currently Sent or Sending (never downgrade Call Booked/Won)."""
        return self._col.find_one_and_update(
            {"lead_key": lead_key, "status": {"$in": ["Sent", "Sending"]}},
            {"$set": fields},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )

    def count_total(self) -> int:
        return self._col.count_documents({})

    def count_summary(self) -> dict[str, Any]:
        total = self._col.count_documents({})
        by_batch = list(
            self._col.aggregate([
                {"$group": {"_id": "$batch", "count": {"$sum": 1}}},
                {"$sort": {"_id": 1}},
            ])
        )
        by_status = list(
            self._col.aggregate([
                {"$group": {"_id": "$status", "count": {"$sum": 1}}},
                {"$sort": {"_id": 1}},
            ])
        )
        return {
            "total": total,
            "by_batch": {row["_id"]: row["count"] for row in by_batch},
            "by_status": {row["_id"]: row["count"] for row in by_status},
        }


class PphRepository:
    """Persistence operations for freelance `pph_projects` and `pph_proposals` collections."""

    def __init__(self, db: Database) -> None:
        self._projects = db["pph_projects"]
        self._proposals = db["pph_proposals"]

    def upsert_projects(self, projects: list[dict[str, Any]], timestamp: str) -> int:
        if not projects:
            return 0
        ops = [
            UpdateOne(
                {"project_url": p["project_url"]},
                {
                    "$set": {**p, "last_seen_at": timestamp},
                    "$setOnInsert": {"first_seen_at": timestamp},
                },
                upsert=True,
            )
            for p in projects
        ]
        res = self._projects.bulk_write(ops)
        return res.upserted_count + res.matched_count

    def upsert_proposals(self, proposals: list[dict[str, Any]], timestamp: str) -> int:
        """Upsert scored proposals while preserving manual workflow status on existing docs."""
        if not proposals:
            return 0
        ops = []
        for p in proposals:
            mutable = dict(p)
            initial_status = mutable.pop("status", "draft")
            ops.append(
                UpdateOne(
                    {"project_url": p["project_url"]},
                    {
                        "$set": {**mutable, "updated_at": timestamp},
                        "$setOnInsert": {"status": initial_status},
                    },
                    upsert=True,
                )
            )
        res = self._proposals.bulk_write(ops)
        return res.upserted_count + res.matched_count

    def list_proposals(
        self,
        tier: str | None = None,
        source: str | None = None,
        country: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {}
        if tier:
            query["tier"] = tier
        if source:
            query["source"] = source
        if country:
            query["country"] = country
        return list(self._proposals.find(query, {"_id": 0}).sort([("score", -1), ("title", 1)]).limit(limit))

    def update_proposal(self, project_url: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        fields = {**fields, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        return self._proposals.find_one_and_update(
            {"project_url": project_url},
            {"$set": fields},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )

    def count_projects(self) -> int:
        return self._projects.count_documents({})

    def count_proposals(self, actionable_only: bool = False) -> int:
        query = {"tier": {"$ne": "skip"}} if actionable_only else {}
        return self._proposals.count_documents(query)


class SentMailRepository:
    """Persistence operations for `sent_mail` email tracking."""

    def __init__(self, db: Database) -> None:
        self._col = db["sent_mail"]

    def record_sent(self, doc: dict[str, Any]) -> None:
        self._col.update_one({"message_id": doc["message_id"]}, {"$set": doc}, upsert=True)

    def list_pending_replies(self) -> list[dict[str, Any]]:
        return list(self._col.find({"replied_at": None}, {"_id": 0}))

    def list_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._col.find({}, {"_id": 0}).sort("sent_at", -1).limit(limit))

    def mark_replied(self, message_id: str, reply_fields: dict[str, Any]) -> None:
        self._col.update_one({"message_id": message_id}, {"$set": reply_fields})

    def count_summary(self) -> dict[str, int]:
        total = self._col.count_documents({})
        replied = self._col.count_documents({"replied_at": {"$ne": None}})
        return {"total": total, "replied": replied, "awaiting": total - replied}


class PlaybookRepository:
    """Persistence operations for `playbooks` (objection scripts, pricing anchors, notes)."""

    def __init__(self, db: Database) -> None:
        self._col = db["playbooks"]

    def list_all(self) -> list[dict[str, Any]]:
        return list(self._col.find({}, {"_id": 0}).sort("playbook_key", 1))

    def get_by_key(self, playbook_key: str) -> dict[str, Any] | None:
        return self._col.find_one({"playbook_key": playbook_key}, {"_id": 0})

    def upsert_one(self, doc: dict[str, Any]) -> dict[str, Any]:
        self._col.update_one(
            {"playbook_key": doc["playbook_key"]},
            {"$set": doc},
            upsert=True,
        )
        return self.get_by_key(doc["playbook_key"]) or doc

    def count_total(self) -> int:
        return self._col.count_documents({})


class IdeaRepository:
    """Persistence operations for the `ideas` collection (getIdea 5-step pipeline)."""

    def __init__(self, db: Database) -> None:
        self._col = db["ideas"]

    def upsert_one(self, doc: dict[str, Any]) -> dict[str, Any]:
        mutable = dict(doc)
        initial_status = mutable.pop("status", "exploring")
        initial_created = mutable.pop("created_at", "")
        initial_angle = mutable.pop("chosen_angle", "")
        notes = mutable.pop("validation_notes", "")
        on_insert: dict[str, Any] = {
            "status": initial_status,
            "created_at": initial_created,
            "chosen_angle": initial_angle,
        }
        if notes:
            mutable["validation_notes"] = notes
        else:
            on_insert["validation_notes"] = ""
        self._col.update_one(
            {"idea_key": doc["idea_key"]},
            {"$set": mutable, "$setOnInsert": on_insert},
            upsert=True,
        )
        return self.get_by_key(doc["idea_key"]) or doc

    def list_all(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = {"status": status} if status else {}
        return list(self._col.find(query, {"_id": 0}).sort("updated_at", -1).limit(limit))

    def get_by_key(self, idea_key: str) -> dict[str, Any] | None:
        return self._col.find_one({"idea_key": idea_key}, {"_id": 0})

    def update_fields(self, idea_key: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        res = self._col.update_one({"idea_key": idea_key}, {"$set": fields})
        if res.matched_count == 0:
            return None
        return self.get_by_key(idea_key)

    def count_total(self) -> int:
        return self._col.count_documents({})


class LocalLeadGenRepository:
    """Persistence operations for `local_leadgen_sites` (6-step US rank-and-rent tracker)."""

    _PRESERVED_ON_INSERT = (
        "status",
        "created_at",
        "domain_purchased",
        "google_search_console_submitted",
        "free_trial_calls_given",
        "partner_company_name",
        "partner_company_email",
        "notes",
    )

    def __init__(self, db: Database) -> None:
        self._col = db["local_leadgen_sites"]

    def upsert_one(self, doc: dict[str, Any]) -> dict[str, Any]:
        """Upsert rank-and-rent blueprint while preserving PATCHed operational progress fields."""
        mutable = dict(doc)
        on_insert: dict[str, Any] = {}
        for field_name in self._PRESERVED_ON_INSERT:
            if field_name in mutable:
                on_insert[field_name] = mutable.pop(field_name)
        self._col.update_one(
            {"site_key": doc["site_key"]},
            {"$set": mutable, "$setOnInsert": on_insert},
            upsert=True,
        )
        return self.get_by_key(doc["site_key"]) or doc

    def list_all(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = {"status": status} if status else {}
        return list(self._col.find(query, {"_id": 0}).sort("updated_at", -1).limit(limit))

    def get_by_key(self, site_key: str) -> dict[str, Any] | None:
        return self._col.find_one({"site_key": site_key}, {"_id": 0})

    def update_fields(self, site_key: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        res = self._col.update_one({"site_key": site_key}, {"$set": fields})
        if res.matched_count == 0:
            return None
        return self.get_by_key(site_key)

    def count_total(self) -> int:
        return self._col.count_documents({})
