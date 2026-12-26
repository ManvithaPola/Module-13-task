"""Event-driven entry: idempotent ingestion (duplicate deliveries) and a dead-letter queue."""
from __future__ import annotations

import json
from typing import Any

from .config import Policy
from .engine import RunResult, WorkflowEngine
from .store import Store


class EventIngestor:
    def __init__(self, store: Store, policy: Policy, engine: WorkflowEngine):
        self.store, self.policy, self.engine = store, policy, engine

    def ingest(self, event: dict[str, Any]) -> dict[str, Any]:
        """event = {"event_id": str, "type": "case.received", "payload": {case...}}.

        Queues may deliver an event more than once: the event id is the idempotency key, so a repeated
        delivery is recorded and ignored. Returns an 'accepted' job descriptor immediately (async)."""
        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            raise ValueError("event has no event_id (needed as idempotency key)")
        payload = event.get("payload") or {}
        case_id = str(payload.get("case_id") or "") or None
        if not self.store.insert_event(event_id, case_id, event):
            return {"event_id": event_id, "status": "duplicate_ignored", "job_id": case_id,
                    "deliveries": self.store.get_event(event_id)["deliveries"]}  # type: ignore[index]
        try:
            job = self.engine.submit(payload)
        except Exception as exc:  # malformed payload: fail the event through the bounded-attempt path
            self._record_failure(event_id, event, f"{type(exc).__name__}: {exc}")
            return {"event_id": event_id, "status": "failed", "error": str(exc)}
        return {"event_id": event_id, "status": "accepted", **job}

    def process(self, event_id: str) -> dict[str, Any]:
        """Run the workflow for an accepted event. Repeated infrastructure failures go to the DLQ."""
        ev = self.store.get_event(event_id)
        if not ev:
            raise KeyError(event_id)
        if ev["status"] in ("processed", "dead_lettered"):
            return {"event_id": event_id, "status": ev["status"], "note": "already final"}
        try:
            res: RunResult = self.engine.run(ev["case_id"])
        except Exception as exc:
            return self._record_failure(event_id, json.loads(ev["payload_json"]), f"{type(exc).__name__}: {exc}")
        self.store.update_event(event_id, status="processed", attempts=ev["attempts"] + 1)
        return {"event_id": event_id, "status": "processed", "run_status": res.status}

    def _record_failure(self, event_id: str, event: dict[str, Any], error: str) -> dict[str, Any]:
        ev = self.store.get_event(event_id)
        attempts = (ev["attempts"] if ev else 0) + 1
        if attempts >= self.policy.events.max_delivery_attempts:
            self.store.update_event(event_id, status="dead_lettered", attempts=attempts, last_error=error)
            self.store.move_to_dead_letter(event_id, event, attempts, error)
            return {"event_id": event_id, "status": "dead_lettered", "attempts": attempts, "error": error}
        self.store.update_event(event_id, status="failed", attempts=attempts, last_error=error)
        return {"event_id": event_id, "status": "failed", "attempts": attempts, "error": error}

    def retry_failed(self) -> list[dict[str, Any]]:
        out = []
        for ev in self.store._all("SELECT event_id FROM events WHERE status IN ('received','failed','accepted')"):
            out.append(self.process(ev["event_id"]))
        return out
