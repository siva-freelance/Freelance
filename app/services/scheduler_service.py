"""Lock-guarded periodic background scheduler for 24/7 lead discovery inside FastAPI."""

from contextlib import contextmanager
from datetime import datetime, timezone
import inspect
import logging
import threading
from typing import Any, Callable, Iterator
import uuid

from app.services.correlation import log_event, reset_request_id, set_request_id

logger = logging.getLogger("freelance_mvc")


class BackgroundSearchScheduler:
    """Runs periodic discovery without overlapping active HTTP /api/search execution."""

    def __init__(
        self,
        runner_fn: Callable[..., dict[str, Any]],
        *,
        interval_seconds: float = 3600.0,
        startup_delay_seconds: float = 10.0,
    ) -> None:
        self._runner_fn = runner_fn
        self._interval = max(1.0, float(interval_seconds))
        self._startup_delay = max(0.0, float(startup_delay_seconds))
        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._running = False
        self._cycles_completed = 0
        self._cycles_skipped = 0
        self._cycles_failed = 0
        self._last_started_at = ""
        self._last_finished_at = ""
        self._last_error = ""
        self._last_summary: dict[str, Any] = {}

    @contextmanager
    def hold_lock(self, *, blocking: bool = True) -> Iterator[bool]:
        """Acquire mutual-exclusion lock around a search run."""
        acquired = self._run_lock.acquire(blocking=blocking)
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            self._run_lock.release()

    def _invoke_runner(self, full_rotation: bool) -> dict[str, Any]:
        sig = inspect.signature(self._runner_fn)
        if len(sig.parameters) == 0:
            return self._runner_fn()
        return self._runner_fn(full_rotation)

    def run_once(
        self,
        *,
        trigger: str = "background",
        full_rotation: bool = False,
        blocking: bool = False,
    ) -> dict[str, Any]:
        """Execute one search cycle if the run lock is free; skip cleanly on contention."""
        with self.hold_lock(blocking=blocking) as acquired:
            if not acquired:
                with self._state_lock:
                    self._cycles_skipped += 1
                log_event(logger, "scheduler_tick_skipped", trigger=trigger, reason="search_already_running")
                return {"status": "skipped", "reason": "search_already_running"}

            started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with self._state_lock:
                self._running = True
                self._last_started_at = started_at

            token = set_request_id(f"bg-{uuid.uuid4().hex[:12]}")
            try:
                result = self._invoke_runner(full_rotation)
                summary = {
                    "leads_saved": int(result.get("total_leads_saved") or 0),
                    "proposals_saved": int(result.get("proposals_saved") or 0),
                    "templates_generated": int(result.get("templates_generated") or 0),
                    "local_discovered": int(result.get("local_leads_discovered") or 0),
                }
                with self._state_lock:
                    self._cycles_completed += 1
                    self._last_finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._last_error = ""
                    self._last_summary = summary
                log_event(logger, "scheduler_tick_completed", trigger=trigger, **summary)
                return {"status": "ok", **summary}
            except Exception as exc:  # noqa: BLE001 — keep 24/7 loop alive on external/DB hiccups
                err_name = type(exc).__name__
                with self._state_lock:
                    self._cycles_failed += 1
                    self._last_finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._last_error = err_name
                log_event(logger, "scheduler_tick_failed", level=logging.ERROR, trigger=trigger, error=err_name)
                return {"status": "error", "error": err_name}
            finally:
                with self._state_lock:
                    self._running = False
                reset_request_id(token)

    def _loop(self) -> None:
        if self._startup_delay > 0 and self._stop_event.wait(self._startup_delay):
            return
        while not self._stop_event.is_set():
            self.run_once(trigger="background", full_rotation=False, blocking=False)
            if self._stop_event.wait(self._interval):
                break

    def start(self) -> None:
        """Start daemon scheduler thread once if not already active."""
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="render-24x7-search-scheduler",
                daemon=True,
            )
            self._thread.start()
            log_event(
                logger,
                "scheduler_started",
                interval_seconds=self._interval,
                startup_delay_seconds=self._startup_delay,
            )

    def stop(self, timeout_seconds: float = 5.0) -> None:
        """Signal scheduler thread to stop gracefully."""
        self._stop_event.set()
        with self._state_lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_seconds)

    def snapshot(self) -> dict[str, Any]:
        """Return thread-safe runtime telemetry for diagnostics."""
        with self._state_lock:
            return {
                "enabled": self._thread is not None and self._thread.is_alive(),
                "running": self._running,
                "interval_seconds": self._interval,
                "cycles_completed": self._cycles_completed,
                "cycles_skipped": self._cycles_skipped,
                "cycles_failed": self._cycles_failed,
                "last_started_at": self._last_started_at,
                "last_finished_at": self._last_finished_at,
                "last_error": self._last_error,
                "last_summary": dict(self._last_summary),
            }
