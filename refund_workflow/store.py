"""SQLite persistence: runs, step checkpoints, trace, approvals, human queue, events, DLQ and the
simulated external systems (payment gateway, email, ticketing) with idempotency keys."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  case_id TEXT PRIMARY KEY, status TEXT NOT NULL, current_step TEXT, case_json TEXT NOT NULL,
  policy_version TEXT NOT NULL, segment INTEGER NOT NULL DEFAULT 0, result_json TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
  case_id TEXT NOT NULL, step TEXT NOT NULL, status TEXT NOT NULL, output_json TEXT NOT NULL,
  segment INTEGER NOT NULL, completed_at TEXT NOT NULL, PRIMARY KEY (case_id, step)
);
CREATE TABLE IF NOT EXISTS trace (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, segment INTEGER NOT NULL, ts TEXT NOT NULL,
  kind TEXT NOT NULL, step TEXT, data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trace_case ON trace(case_id, id);
CREATE TABLE IF NOT EXISTS approvals (
  case_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL, status TEXT NOT NULL, required_roles TEXT NOT NULL,
  triggers TEXT NOT NULL, proposed_action TEXT NOT NULL, context TEXT NOT NULL, approver TEXT, decision TEXT,
  note TEXT, decided_at TEXT, created_at TEXT NOT NULL, reminder_sent_at TEXT, escalated_at TEXT,
  escalated_to_role TEXT
);
CREATE TABLE IF NOT EXISTS human_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, reason TEXT NOT NULL, summary_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', note TEXT, created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY, case_id TEXT, payload_json TEXT NOT NULL, status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, received_at TEXT NOT NULL, deliveries INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS dead_letters (
  event_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL, attempts INTEGER NOT NULL, last_error TEXT,
  moved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ext_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, idempotency_key TEXT NOT NULL, payload_json TEXT NOT NULL,
  duplicate INTEGER NOT NULL, ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ext_effects (
  idempotency_key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload_json TEXT NOT NULL, result_json TEXT NOT NULL,
  ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, kind TEXT NOT NULL, recipient TEXT NOT NULL,
  message TEXT NOT NULL, ts TEXT NOT NULL
);
"""


def _dump(o: Any) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)


class Store:
    def __init__(self, path: str | Path = ":memory:", clock: Optional[Callable[[], datetime]] = None):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def now(self) -> str:
        return self.clock().isoformat()

    def close(self) -> None:
        self._conn.close()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple = ()) -> Optional[dict[str, Any]]:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    # ------------------------------------------------------------------ runs
    def create_run(self, case_id: str, case: dict, policy_version: str, status: str = "queued") -> bool:
        now = self.now()
        cur = self._exec(
            "INSERT OR IGNORE INTO runs(case_id,status,case_json,policy_version,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (case_id, status, _dump(case), policy_version, now, now))
        return cur.rowcount == 1

    def get_run(self, case_id: str) -> Optional[dict[str, Any]]:
        r = self._one("SELECT * FROM runs WHERE case_id=?", (case_id,))
        if r:
            r["case"] = json.loads(r["case_json"])
            r["result"] = json.loads(r["result_json"]) if r["result_json"] else None
        return r

    def update_run(self, case_id: str, **fields: Any) -> None:
        if "result" in fields:
            fields["result_json"] = _dump(fields.pop("result"))
        fields["updated_at"] = self.now()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE runs SET {cols} WHERE case_id=?", (*fields.values(), case_id))

    def list_runs(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        if status:
            return self._all("SELECT case_id,status,current_step,updated_at FROM runs WHERE status=? ORDER BY created_at", (status,))
        return self._all("SELECT case_id,status,current_step,updated_at FROM runs ORDER BY created_at")

    # ------------------------------------------------------------------ steps (checkpoints)
    def get_steps(self, case_id: str) -> dict[str, dict[str, Any]]:
        rows = self._all("SELECT * FROM steps WHERE case_id=?", (case_id,))
        return {r["step"]: {**r, "output": json.loads(r["output_json"])} for r in rows}

    def save_step(self, case_id: str, step: str, status: str, output: dict, segment: int) -> None:
        """Atomic checkpoint: step output + run pointer in one transaction."""
        now = self.now()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO steps(case_id,step,status,output_json,segment,completed_at) VALUES(?,?,?,?,?,?)",
                (case_id, step, status, _dump(output), segment, now))
            self._conn.execute("UPDATE runs SET current_step=?, updated_at=? WHERE case_id=?", (step, now, case_id))
            self._conn.commit()

    # ------------------------------------------------------------------ trace
    def add_trace(self, case_id: str, segment: int, kind: str, step: Optional[str], data: dict) -> None:
        self._exec("INSERT INTO trace(case_id,segment,ts,kind,step,data_json) VALUES(?,?,?,?,?,?)",
                   (case_id, segment, self.now(), kind, step, _dump(data)))

    def get_trace(self, case_id: str, kind: Optional[str] = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM trace WHERE case_id=?", [case_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        rows = self._all(sql + " ORDER BY id", tuple(params))
        for r in rows:
            r["data"] = json.loads(r.pop("data_json"))
        return rows

    # ------------------------------------------------------------------ approvals
    def create_approval(self, rec: dict[str, Any]) -> bool:
        cur = self._exec(
            "INSERT OR IGNORE INTO approvals(case_id,approval_id,status,required_roles,triggers,proposed_action,context,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (rec["case_id"], rec["approval_id"], "pending", _dump(rec["required_roles"]), _dump(rec["triggers"]),
             _dump(rec["proposed_action"]), _dump(rec["context"]), self.now()))
        return cur.rowcount == 1

    @staticmethod
    def _approval_row(r: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if r:
            for k in ("required_roles", "triggers", "proposed_action", "context"):
                r[k] = json.loads(r[k])
        return r

    def get_approval(self, case_id: str) -> Optional[dict[str, Any]]:
        return self._approval_row(self._one("SELECT * FROM approvals WHERE case_id=?", (case_id,)))

    def list_approvals(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM approvals" + (" WHERE status=?" if status else "") + " ORDER BY created_at",
                         (status,) if status else ())
        return [self._approval_row(r) for r in rows]

    def decide_approval(self, case_id: str, status: str, decision: str, approver: str, note: str,
                        proposed_action: Optional[dict] = None) -> bool:
        """Only a still-pending approval can be decided (first decision wins)."""
        sets, params = "status=?, decision=?, approver=?, note=?, decided_at=?", [status, decision, approver, note, self.now()]
        if proposed_action is not None:
            sets += ", proposed_action=?"
            params.append(_dump(proposed_action))
        cur = self._exec(f"UPDATE approvals SET {sets} WHERE case_id=? AND status='pending'", (*params, case_id))
        return cur.rowcount == 1

    def update_approval(self, case_id: str, **fields: Any) -> None:
        if "required_roles" in fields:
            fields["required_roles"] = _dump(fields["required_roles"])
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE approvals SET {cols} WHERE case_id=?", (*fields.values(), case_id))

    # ------------------------------------------------------------------ human queue
    def add_human_queue(self, case_id: str, reason: str, summary: dict) -> None:
        if self._one("SELECT id FROM human_queue WHERE case_id=? AND status='open'", (case_id,)):
            return
        self._exec("INSERT INTO human_queue(case_id,reason,summary_json,created_at) VALUES(?,?,?,?)",
                   (case_id, reason, _dump(summary), self.now()))

    def list_human_queue(self, status: str = "open") -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM human_queue WHERE status=? ORDER BY id", (status,))
        for r in rows:
            r["summary"] = json.loads(r.pop("summary_json"))
        return rows

    def resolve_human_queue(self, case_id: str, note: str) -> int:
        return self._exec("UPDATE human_queue SET status='resolved', note=?, resolved_at=? WHERE case_id=? AND status='open'",
                          (note, self.now(), case_id)).rowcount

    # ------------------------------------------------------------------ notifications
    def add_notification(self, case_id: str, kind: str, recipient: str, message: str) -> None:
        self._exec("INSERT INTO notifications(case_id,kind,recipient,message,ts) VALUES(?,?,?,?,?)",
                   (case_id, kind, recipient, message, self.now()))

    def list_notifications(self, case_id: Optional[str] = None) -> list[dict[str, Any]]:
        if case_id:
            return self._all("SELECT * FROM notifications WHERE case_id=? ORDER BY id", (case_id,))
        return self._all("SELECT * FROM notifications ORDER BY id")

    # ------------------------------------------------------------------ events / DLQ
    def get_event(self, event_id: str) -> Optional[dict[str, Any]]:
        return self._one("SELECT * FROM events WHERE event_id=?", (event_id,))

    def insert_event(self, event_id: str, case_id: Optional[str], payload: dict) -> bool:
        cur = self._exec("INSERT OR IGNORE INTO events(event_id,case_id,payload_json,status,received_at) VALUES(?,?,?,?,?)",
                         (event_id, case_id, _dump(payload), "received", self.now()))
        if cur.rowcount == 0:
            self._exec("UPDATE events SET deliveries=deliveries+1 WHERE event_id=?", (event_id,))
        return cur.rowcount == 1

    def update_event(self, event_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE events SET {cols} WHERE event_id=?", (*fields.values(), event_id))

    def move_to_dead_letter(self, event_id: str, payload: dict, attempts: int, error: str) -> None:
        self._exec("INSERT OR REPLACE INTO dead_letters(event_id,payload_json,attempts,last_error,moved_at) VALUES(?,?,?,?,?)",
                   (event_id, _dump(payload), attempts, error, self.now()))

    def list_dead_letters(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM dead_letters ORDER BY moved_at")

    # ------------------------------------------------------------------ simulated external systems
    def ext_call(self, kind: str, key: str, payload: dict, produce: Callable[[], dict]) -> tuple[dict, bool]:
        """Idempotent side effect. Returns (result, duplicate). Every request is logged."""
        with self._lock:
            existing = self._one("SELECT * FROM ext_effects WHERE idempotency_key=?", (key,))
            if existing:
                if json.loads(existing["payload_json"]) != json.loads(_dump(payload)):
                    self._conn.execute(
                        "INSERT INTO ext_calls(kind,idempotency_key,payload_json,duplicate,ts) VALUES(?,?,?,?,?)",
                        (kind, key, _dump(payload), 1, self.now()))
                    self._conn.commit()
                    raise IdempotencyConflict(f"idempotency key {key} reused with a different payload")
                self._conn.execute("INSERT INTO ext_calls(kind,idempotency_key,payload_json,duplicate,ts) VALUES(?,?,?,?,?)",
                                   (kind, key, _dump(payload), 1, self.now()))
                self._conn.commit()
                return json.loads(existing["result_json"]), True
            result = produce()
            self._conn.execute("INSERT INTO ext_effects(idempotency_key,kind,payload_json,result_json,ts) VALUES(?,?,?,?,?)",
                               (key, kind, _dump(payload), _dump(result), self.now()))
            self._conn.execute("INSERT INTO ext_calls(kind,idempotency_key,payload_json,duplicate,ts) VALUES(?,?,?,?,?)",
                               (kind, key, _dump(payload), 0, self.now()))
            self._conn.commit()
            return result, False

    def ext_effects(self, kind: Optional[str] = None) -> list[dict[str, Any]]:
        if kind:
            return self._all("SELECT * FROM ext_effects WHERE kind=? ORDER BY ts", (kind,))
        return self._all("SELECT * FROM ext_effects ORDER BY ts")

    def ext_call_count(self, kind: str, key_contains: Optional[str] = None) -> int:
        """Number of REQUESTS received by the simulated external system (including duplicates)."""
        if key_contains:
            return self._one("SELECT COUNT(*) AS n FROM ext_calls WHERE kind=? AND idempotency_key LIKE ?",
                             (kind, f"%{key_contains}%"))["n"]
        return self._one("SELECT COUNT(*) AS n FROM ext_calls WHERE kind=?", (kind,))["n"]


class IdempotencyConflict(Exception):
    pass
