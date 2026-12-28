"""MongoDB connection manager with thread-safe initialization, explicit timeouts, and index setup."""

import threading
from pymongo import MongoClient
from pymongo.database import Database

from app.config.settings import Settings


class MongoManager:
    """Manages a single MongoClient instance with explicit timeouts and idempotent index setup."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: MongoClient | None = None
        self._lock = threading.Lock()

    def connect(self) -> Database:
        """Open the MongoClient thread-safely if needed and return the configured database."""
        if not self._settings.mongo_uri:
            raise ValueError("MONGO_STRING is missing in .env; cannot connect to MongoDB.")
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._client = MongoClient(
                        self._settings.mongo_uri,
                        serverSelectionTimeoutMS=self._settings.mongo_server_selection_timeout_ms,
                        socketTimeoutMS=self._settings.mongo_socket_timeout_ms,
                    )
        return self._client[self._settings.mongo_db_name]

    def ensure_indexes(self) -> None:
        """Create required unique and query indexes idempotently."""
        db = self.connect()
        db["leads"].create_index("lead_key", unique=True)
        db["leads"].create_index([("batch", 1), ("status", 1), ("rank", 1)])
        db["pph_projects"].create_index("project_url", unique=True)
        db["pph_projects"].create_index([("source", 1), ("country", 1)])
        db["pph_proposals"].create_index("project_url", unique=True)
        db["pph_proposals"].create_index([("source", 1), ("tier", 1), ("score", -1)])
        db["sent_mail"].create_index("message_id", unique=True)
        db["sent_mail"].create_index("replied_at")
        db["playbooks"].create_index("playbook_key", unique=True)

    def ping(self) -> bool:
        """Verify MongoDB server reachability within the configured selection timeout."""
        db = self.connect()
        res = db.client.admin.command("ping")
        return bool(res.get("ok"))

    def close(self) -> None:
        """Close the underlying MongoClient cleanly."""
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None
