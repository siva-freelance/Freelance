"""MongoDB repositories encapsulating all database reads and atomic/idempotent writes."""

from typing import Any
from pymongo import UpdateOne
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
            query["email"] = {"$ne": ""}
        elif has_email is False:
            query["email"] = ""
        cursor = self._col.find(query, {"_id": 0}).sort([("batch", 1), ("rank", 1)]).limit(limit)
        return list(cursor)

    def get_by_key(self, lead_key: str) -> dict[str, Any] | None:
        return self._col.find_one({"lead_key": lead_key}, {"_id": 0})

    def find_ready_to_send(self, batch: str) -> list[dict[str, Any]]:
        query = {
            "batch": batch,
            "email": {"$ne": ""},
            "email_body": {"$ne": ""},
            "status": "Not Sent",
        }
        return list(self._col.find(query, {"_id": 0}).sort("rank", 1))

    def upsert_many(self, docs: list[dict[str, Any]]) -> int:
        if not docs:
            return 0
        ops = [UpdateOne({"lead_key": d["lead_key"]}, {"$set": d}, upsert=True) for d in docs]
        res = self._col.bulk_write(ops)
        return res.upserted_count + res.matched_count

    def upsert_one(self, doc: dict[str, Any]) -> dict[str, Any]:
        self._col.update_one({"lead_key": doc["lead_key"]}, {"$set": doc}, upsert=True)
        return self.get_by_key(doc["lead_key"]) or doc

    def update_fields(self, lead_key: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        res = self._col.update_one({"lead_key": lead_key}, {"$set": fields})
        if res.matched_count == 0:
            return None
        return self.get_by_key(lead_key)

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
    """Persistence operations for PeoplePerHour `pph_projects` and `pph_proposals` collections."""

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
        if not proposals:
            return 0
        ops = [
            UpdateOne(
                {"project_url": p["project_url"]},
                {"$set": {**p, "updated_at": timestamp}},
                upsert=True,
            )
            for p in proposals
        ]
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

    def count_proposals(self) -> int:
        return self._proposals.count_documents({})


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
