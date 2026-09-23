from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .contracts import *


class BudgetExceeded(RuntimeError):
    pass


class RunClosed(RuntimeError):
    pass


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE NOT NULL,
                    request_hash TEXT NOT NULL, task TEXT NOT NULL, configuration TEXT NOT NULL,
                    status TEXT NOT NULL, check_status TEXT NOT NULL, stop_reason TEXT,
                    created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS versions (
                    version_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS versions_no_update BEFORE UPDATE ON versions
                    BEGIN SELECT RAISE(ABORT, 'immutable version'); END;
                CREATE TRIGGER IF NOT EXISTS versions_no_delete BEFORE DELETE ON versions
                    BEGIN SELECT RAISE(ABORT, 'immutable version'); END;
                CREATE TABLE IF NOT EXISTS work_sets (
                    work_set_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, work_item_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL, status TEXT NOT NULL, payload TEXT,
                    UNIQUE(work_item_id, attempt_number));
                CREATE TABLE IF NOT EXISTS usage_entries (
                    call_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                    state TEXT NOT NULL, reserved REAL NOT NULL, actual REAL, usage TEXT);
                CREATE TABLE IF NOT EXISTS deliveries (
                    run_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS exports (
                    run_id TEXT NOT NULL, format TEXT NOT NULL, status TEXT NOT NULL,
                    path TEXT, content_hash TEXT, error TEXT,
                    PRIMARY KEY(run_id, format));
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    event TEXT NOT NULL, payload TEXT NOT NULL);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def create_run(
        self, task: TaskInput, snapshot: ConfigurationSnapshot, key: str
    ) -> tuple[str, bool]:
        request_hash = digest(
            {
                "task": task.model_dump(mode="json"),
                "configuration": snapshot.model_dump(mode="json"),
            }
        )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM runs WHERE idempotency_key=?", (key,)
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise ValueError("同一幂等键对应不同请求或配置")
                return existing["run_id"], False
            run_id = "run-" + uuid.uuid4().hex
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    key,
                    request_hash,
                    canonical(task),
                    canonical(snapshot),
                    "queued",
                    "not_checked",
                    None,
                    time.time(),
                ),
            )
            return run_id, True

    def read_run(self, run_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        result = dict(row)
        result["task"] = json.loads(result["task"])
        result["configuration"] = json.loads(result["configuration"])
        return result

    def claim(self, run_id: str) -> bool:
        with self.connect() as db:
            return (
                db.execute(
                    "UPDATE runs SET status='running' WHERE run_id=? AND status='queued'",
                    (run_id,),
                ).rowcount
                == 1
            )

    def run_status(self, run_id: str) -> str:
        with self.connect() as db:
            row = db.execute(
                "SELECT status FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return row[0]

    def finish(self, run_id: str, status: str, check_status: str, reason: str):
        with self.connect() as db:
            db.execute(
                "UPDATE runs SET status=?,check_status=?,stop_reason=? WHERE run_id=? AND status='running'",
                (status, check_status, reason, run_id),
            )

    def cancel(self, run_id: str) -> bool:
        with self.connect() as db:
            return (
                db.execute(
                    "UPDATE runs SET status='cancelled',check_status='incomplete',stop_reason='teacher_cancelled' "
                    "WHERE run_id=? AND status IN ('queued','running','waiting_input')",
                    (run_id,),
                ).rowcount
                == 1
            )

    def record_work_set(self, run_id: str, expected: ExpectedWorkSet):
        with self.connect() as db:
            db.execute(
                "INSERT INTO work_sets VALUES (?,?,?)",
                (expected.work_set_id, run_id, canonical(expected)),
            )

    def start_attempt(self, run_id: str, work_id: str, attempt_number: int) -> str:
        attempt_id = "attempt-" + uuid.uuid4().hex
        with self.connect() as db:
            if (
                db.execute(
                    "SELECT status FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()[0]
                != "running"
            ):
                raise RunClosed("运行已停止")
            db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,NULL)",
                (attempt_id, run_id, work_id, attempt_number, "active"),
            )
        return attempt_id

    def finish_attempt(self, result: NodeResult) -> bool:
        with self.connect() as db:
            # No late completion can overwrite a closed attempt or cancelled run.
            if (
                result.execution_status == "completed"
                and db.execute(
                    "SELECT status FROM runs WHERE run_id=?", (result.binding.run_id,)
                ).fetchone()[0]
                != "running"
            ):
                return False
            return (
                db.execute(
                    "UPDATE attempts SET status=?,payload=? WHERE attempt_id=? AND status='active'",
                    (result.execution_status, canonical(result), result.attempt_id),
                ).rowcount
                == 1
            )

    def reserve_call(
        self, run_id: str, attempt_id: str, limits: Limits, reserved: float
    ) -> str:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                db.execute(
                    "SELECT status FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()[0]
                != "running"
            ):
                raise RunClosed("运行已停止")
            count, cost = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(COALESCE(actual,reserved)),0) "
                "FROM usage_entries WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if count >= limits.max_model_calls or cost + reserved > limits.cost_limit:
                raise BudgetExceeded("model_call_or_cost_limit")
            call_id = "call-" + uuid.uuid4().hex
            db.execute(
                "INSERT INTO usage_entries VALUES (?,?,?,?,?,NULL,NULL)",
                (call_id, run_id, attempt_id, "sent", reserved),
            )
        return call_id

    def settle_call(self, call_id: str, usage: Usage | None, failed: bool = False):
        with self.connect() as db:
            db.execute(
                "UPDATE usage_entries SET state=?,actual=?,usage=? WHERE call_id=? AND state='sent'",
                (
                    (
                        "unknown"
                        if usage is None or usage.actual_cost is None
                        else ("failed" if failed else "succeeded")
                    ),
                    None if usage is None else usage.actual_cost,
                    None if usage is None else canonical(usage),
                    call_id,
                ),
            )

    def usage(self, run_id: str) -> dict:
        with self.connect() as db:
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM usage_entries WHERE run_id=?", (run_id,)
                )
            ]
        return {
            "model_calls": len(rows),
            "actual_cost": sum(r["actual"] or 0 for r in rows),
            "unknown_cost_calls": sum(r["actual"] is None for r in rows),
            "retained_reservations": sum(
                r["reserved"] for r in rows if r["actual"] is None
            ),
            "entries": rows,
        }

    def save_version(self, version: LessonVersion):
        with self.connect() as db:
            if (
                db.execute(
                    "SELECT status FROM runs WHERE run_id=?", (version.run_id,)
                ).fetchone()[0]
                != "running"
            ):
                raise RunClosed("禁止向已结束运行提交版本")
            existing = db.execute(
                "SELECT payload FROM versions WHERE version_id=?", (version.version_id,)
            ).fetchone()
            if existing:
                if existing[0] != canonical(version):
                    raise ValueError("版本键冲突")
                return
            db.execute(
                "INSERT INTO versions VALUES (?,?,?)",
                (version.version_id, version.run_id, canonical(version)),
            )

    def read_version(self, version_id: str) -> LessonVersion:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM versions WHERE version_id=?", (version_id,)
            ).fetchone()
        if row is None:
            raise KeyError(version_id)
        return LessonVersion.model_validate_json(row[0])

    def versions(self, run_id: str) -> tuple[LessonVersion, ...]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM versions WHERE run_id=? ORDER BY rowid", (run_id,)
            ).fetchall()
        return tuple(LessonVersion.model_validate_json(r[0]) for r in rows)

    def attempts(self, run_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM attempts WHERE run_id=? ORDER BY rowid", (run_id,)
            ).fetchall()
        return [
            dict(r) | {"payload": json.loads(r["payload"]) if r["payload"] else None}
            for r in rows
        ]

    def work_sets(self, run_id: str) -> tuple[ExpectedWorkSet, ...]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM work_sets WHERE run_id=? ORDER BY rowid", (run_id,)
            ).fetchall()
        return tuple(ExpectedWorkSet.model_validate_json(r[0]) for r in rows)

    def event(self, run_id: str, event: str, payload: BaseModel | dict):
        with self.connect() as db:
            db.execute(
                "INSERT INTO events(run_id,event,payload) VALUES (?,?,?)",
                (run_id, event, canonical(payload)),
            )

    def save_delivery(self, snapshot: DeliverySnapshot):
        with self.connect() as db:
            status = db.execute(
                "SELECT status FROM runs WHERE run_id=?", (snapshot.run_id,)
            ).fetchone()[0]
            if status != snapshot.run_status:
                raise RunClosed("交付状态与当前运行不一致")
            existing = db.execute(
                "SELECT payload FROM deliveries WHERE run_id=?", (snapshot.run_id,)
            ).fetchone()
            if existing and existing[0] != canonical(snapshot):
                raise ValueError("交付快照不可覆盖")
            db.execute(
                "INSERT OR IGNORE INTO deliveries VALUES (?,?)",
                (snapshot.run_id, canonical(snapshot)),
            )

    def delivery(self, run_id: str) -> DeliverySnapshot:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM deliveries WHERE run_id=?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError("此运行没有可交付正文")
        return DeliverySnapshot.model_validate_json(row[0])

    def export_status(
        self,
        run_id: str,
        format: str,
        status: str,
        path: str | None = None,
        content_hash: str | None = None,
        error: str | None = None,
    ):
        with self.connect() as db:
            db.execute(
                "INSERT INTO exports VALUES (?,?,?,?,?,?) ON CONFLICT(run_id,format) DO UPDATE SET "
                "status=excluded.status,path=excluded.path,content_hash=excluded.content_hash,error=excluded.error",
                (run_id, format, status, path, content_hash, error),
            )

    def exports(self, run_id: str) -> list[dict]:
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute("SELECT * FROM exports WHERE run_id=?", (run_id,))
            ]
