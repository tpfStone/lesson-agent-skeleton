"""SQLite product persistence: owner isolation, fenced leases and two-level ledger."""
from __future__ import annotations

import json
import math
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from .contracts import canonical, digest
from .storage import Store, BudgetExceeded, RunClosed
from .product_contracts import *


def ident(prefix: str) -> str:
    return prefix + "-" + uuid.uuid4().hex


class ProductStore(Store):
    def __init__(self, path: str | Path):
        super().__init__(path)
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS product_schema(version INTEGER PRIMARY KEY);
            INSERT OR IGNORE INTO product_schema VALUES(2);
            CREATE TABLE IF NOT EXISTS p_runs(
              run_id TEXT PRIMARY KEY, owner TEXT NOT NULL, idem TEXT NOT NULL,
              request_hash TEXT NOT NULL, task TEXT NOT NULL, config TEXT NOT NULL,
              route TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
              stage TEXT NOT NULL DEFAULT '等待开始', check_status TEXT NOT NULL DEFAULT 'not_checked',
              teacher_status TEXT NOT NULL DEFAULT 'not_reviewed', reason TEXT,
              created_at REAL NOT NULL, epoch INTEGER NOT NULL DEFAULT 0,
              lease_token TEXT, lease_until REAL, active_seconds REAL NOT NULL DEFAULT 0,
              active_started REAL, revision_count INTEGER NOT NULL DEFAULT 0,
              resume_count INTEGER NOT NULL DEFAULT 0, head TEXT, UNIQUE(owner,idem));
            CREATE TABLE IF NOT EXISTS p_versions(
              version_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, owner TEXT NOT NULL,
              commit_key TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(run_id,commit_key));
            CREATE TRIGGER IF NOT EXISTS p_version_immutable BEFORE UPDATE ON p_versions
              BEGIN SELECT RAISE(ABORT,'immutable version'); END;
            CREATE TABLE IF NOT EXISTS p_calls(
              request_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, provider TEXT NOT NULL,
              fingerprint TEXT NOT NULL, operation TEXT NOT NULL, attempt INTEGER NOT NULL,
              state TEXT NOT NULL, reserved REAL NOT NULL, currency TEXT,
              actual REAL, price_version TEXT, response TEXT, error TEXT,
              started REAL NOT NULL, finished REAL, epoch INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS p_worksets(
              work_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS p_revisions(
              run_id TEXT NOT NULL, revision_key TEXT NOT NULL, PRIMARY KEY(run_id,revision_key));
            CREATE TABLE IF NOT EXISTS p_reports(
              report_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, version_id TEXT NOT NULL,
              work_id TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(run_id,work_id));
            CREATE TABLE IF NOT EXISTS p_deliveries(
              delivery_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS p_exports(
              delivery_id TEXT NOT NULL, run_id TEXT NOT NULL, format TEXT NOT NULL,
              status TEXT NOT NULL, data BLOB, sha256 TEXT, error TEXT,
              PRIMARY KEY(delivery_id,format));
            CREATE TABLE IF NOT EXISTS p_uploads(
              source_id TEXT PRIMARY KEY, owner TEXT NOT NULL, original BLOB NOT NULL,
              parsed TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS p_events(
              seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
              kind TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS p_tokens(
              token_hash TEXT PRIMARY KEY, owner TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS p_owner_runs ON p_runs(owner,created_at);
            CREATE INDEX IF NOT EXISTS p_call_fingerprint ON p_calls(run_id,fingerprint);
            """)

    def issue_token(self, owner: str) -> str:
        if not owner or len(owner) > 100:
            raise ValueError("身份名长度 1–100")
        token = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("INSERT INTO p_tokens VALUES(?,?,?)", (digest(token), owner, time.time()))
        return token

    def authenticate(self, token: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT owner FROM p_tokens WHERE token_hash=?", (digest(token),)).fetchone()
        return row[0] if row else None

    def create(self, owner: str, task: TaskSpec, config: ProductConfig, route: Route, key: str) -> str:
        if not key or len(key) > 200:
            raise ValueError("idempotency_key 长度 1–200")
        fingerprint = digest({"task": task.model_dump(), "config": config.model_dump()})
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM p_runs WHERE owner=? AND idem=?", (owner, key)).fetchone()
            if previous:
                if previous["request_hash"] != fingerprint:
                    raise ValueError("幂等键已用于不同请求")
                return previous["run_id"]
            if task.base_version_id:
                self._version(db, task.base_version_id, owner)
            if task.source_id:
                if not db.execute("SELECT 1 FROM p_uploads WHERE source_id=? AND owner=?", (task.source_id, owner)).fetchone():
                    raise KeyError("原件不存在")
            run_id = ident("task")
            db.execute("INSERT INTO p_runs(run_id,owner,idem,request_hash,task,config,route,created_at) VALUES(?,?,?,?,?,?,?,?)",
                       (run_id, owner, key, fingerprint, canonical(task), canonical(config), canonical(route), time.time()))
        return run_id

    def _row(self, db, run_id, owner=None):
        sql = "SELECT * FROM p_runs WHERE run_id=?"
        args = [run_id]
        if owner is not None:
            sql += " AND owner=?"
            args.append(owner)
        row = db.execute(sql, args).fetchone()
        if row is None:
            raise KeyError("任务不存在")
        return row

    def read(self, run_id, owner=None) -> dict:
        with self.connect() as db:
            row = dict(self._row(db, run_id, owner))
        for key in ("task", "config", "route"):
            row[key] = json.loads(row[key])
        row.pop("lease_token", None)
        return row

    def list_tasks(self, owner):
        with self.connect() as db:
            ids = [r[0] for r in db.execute("SELECT run_id FROM p_runs WHERE owner=? ORDER BY created_at DESC", (owner,))]
        return [self.read(x, owner) for x in ids]

    def queued(self):
        with self.connect() as db:
            return [r[0] for r in db.execute("SELECT run_id FROM p_runs WHERE status='queued' ORDER BY created_at")]

    def recover_expired(self):
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT * FROM p_runs WHERE status='running' AND lease_until<?", (now,)).fetchall()
            for row in rows:
                unknown = db.execute("SELECT 1 FROM p_calls WHERE run_id=? AND state IN ('sent','unknown')", (row["run_id"],)).fetchone()
                db.execute("UPDATE p_calls SET state='unknown',error='worker_interrupted',finished=? WHERE run_id=? AND state='sent'", (now, row["run_id"]))
                status, reason = ("stopped", "interrupted_unknown_request") if unknown else ("queued", "recovering_saved_results")
                # Charge only the lease-bounded active interval; never count teacher wait.
                active = max(0, min(now, row["lease_until"]) - (row["active_started"] or now))
                db.execute("UPDATE p_runs SET status=?,reason=?,stage=?,active_seconds=active_seconds+?,active_started=NULL,lease_token=NULL,epoch=epoch+1 WHERE run_id=?",
                           (status, reason, "中断，保留结果待复核" if unknown else "恢复已保存结果", active, row["run_id"]))
        return len(rows)

    def acquire(self, run_id, lease_seconds=20) -> str | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, run_id)
            if row["status"] != "queued":
                return None
            token = secrets.token_hex(24)
            db.execute("UPDATE p_runs SET status='running',stage='整理资料',epoch=epoch+1,lease_token=?,lease_until=?,active_started=? WHERE run_id=?",
                       (token, time.time() + lease_seconds, time.time(), run_id))
        return token

    def _guard(self, db, run_id, token):
        try:
            row = self._row(db, run_id)
        except KeyError:
            raise RunClosed("运行已删除") from None
        if row["status"] != "running" or row["lease_token"] != token or (row["lease_until"] or 0) < time.time():
            raise RunClosed("运行已取消、关闭或租约过期")
        config = ProductConfig.model_validate_json(row["config"])
        elapsed = row["active_seconds"] + max(0, time.time() - (row["active_started"] or time.time()))
        if elapsed >= config.active_timeout:
            raise BudgetExceeded("active_timeout")
        return row

    def guard(self, run_id, token):
        with self.connect() as db:
            self._guard(db, run_id, token)

    def heartbeat(self, run_id, token, lease_seconds=20):
        with self.connect() as db:
            self._guard(db, run_id, token)
            db.execute("UPDATE p_runs SET lease_until=? WHERE run_id=? AND lease_token=?", (time.time()+lease_seconds, run_id, token))

    def stage(self, run_id, token, stage):
        with self.connect() as db:
            self._guard(db, run_id, token)
            db.execute("UPDATE p_runs SET stage=? WHERE run_id=?", (stage, run_id))

    def finish(self, run_id, token, status, check_status, reason):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(db, run_id)
            except KeyError:
                return False
            if row["status"] != "running" or row["lease_token"] != token or (row["lease_until"] or 0)<time.time():
                return False
            active = max(0, time.time() - (row["active_started"] or time.time()))
            db.execute("UPDATE p_runs SET status=?,check_status=?,reason=?,stage=?,lease_token=NULL,active_seconds=active_seconds+?,active_started=NULL WHERE run_id=?",
                       (status, check_status, reason, "等待补充" if status == "waiting_input" else "执行已结束", active, run_id))
        return True

    def cancel(self, run_id, owner):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, run_id, owner)
            if row["status"] in {"queued", "running", "waiting_input"}:
                active = max(0, time.time() - row["active_started"]) if row["active_started"] else 0
                db.execute("UPDATE p_runs SET status='cancelled',reason='teacher_cancelled',stage='已取消',check_status='incomplete',lease_token=NULL,epoch=epoch+1,active_seconds=active_seconds+?,active_started=NULL WHERE run_id=?", (active, run_id))

    def resume(self, run_id, owner, task: TaskSpec, route: Route):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, run_id, owner)
            if row["status"] != "waiting_input":
                raise ValueError("仅等待补充的任务可续跑")
            old = TaskSpec.model_validate_json(row["task"])
            if (old.mode, old.base_version_id, old.source_id) != (task.mode, task.base_version_id, task.source_id):
                raise ValueError("续跑不能更换基础稿")
            db.execute("UPDATE p_runs SET task=?,route=?,status='queued',check_status='not_checked',teacher_status='not_reviewed',reason='input_updated',stage='等待继续',resume_count=resume_count+1 WHERE run_id=?",
                       (canonical(task), canonical(route), run_id))
            db.execute("INSERT INTO p_events(run_id,kind,payload,created_at) VALUES(?,?,?,?)",
                       (run_id, "input_updated", canonical({"before": json.loads(row["task"]), "after": task.model_dump(), "old_checks_invalidated": True}), time.time()))

    def consume_revision(self, run_id, token, revision_key=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._guard(db, run_id, token)
            revision_key=revision_key or ident("revision")
            if db.execute("SELECT 1 FROM p_revisions WHERE run_id=? AND revision_key=?",(run_id,revision_key)).fetchone():
                return
            limit = ProductConfig.model_validate_json(row["config"]).revision_rounds
            if row["revision_count"] >= limit:
                raise BudgetExceeded("revision_limit")
            db.execute("UPDATE p_runs SET revision_count=revision_count+1 WHERE run_id=?", (run_id,))
            db.execute("INSERT INTO p_revisions VALUES(?,?)",(run_id,revision_key))

    def reserve(self, run_id, token, request: ModelRequest, provider, fingerprint, attempt, reserved=0., currency=None, price_version=None, project_budgets=None, *, global_unknown_guard=False):
        if not math.isfinite(reserved) or reserved < 0:
            raise ValueError("无效预留金额")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._guard(db, run_id, token)
            if global_unknown_guard and db.execute("SELECT 1 FROM p_calls c LEFT JOIN p_runs r ON r.run_id=c.run_id WHERE c.state='unknown' OR (c.state='sent' AND (r.run_id IS NULL OR r.status!='running' OR r.lease_until<?)) LIMIT 1",(time.time(),)).fetchone():
                raise BudgetExceeded("unknown_usage_requires_reconciliation")
            config = ProductConfig.model_validate_json(row["config"])
            count = db.execute("SELECT count(*) FROM p_calls WHERE run_id=?", (run_id,)).fetchone()[0]
            if count >= config.max_calls:
                raise BudgetExceeded("model_call_limit")
            if currency:
                if not reserved > 0 or not project_budgets or not project_budgets.get(currency, 0) > 0 or not config.budgets.get(currency, 0) > 0:
                    raise BudgetExceeded("paid_budget_not_authorized")
                # No blind reissue while a real request has an unknown settlement.
                if db.execute("SELECT 1 FROM p_calls WHERE currency=? AND state='unknown'", (currency,)).fetchone():
                    raise BudgetExceeded("unknown_usage_requires_reconciliation")
                for condition, args, cap in [("run_id=? AND currency=?", (run_id, currency), config.budgets[currency]), ("currency=?", (currency,), project_budgets[currency])]:
                    cost = db.execute("SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) FROM p_calls WHERE " + condition, args).fetchone()[0]
                    if cost + reserved > cap + 1e-12:
                        raise BudgetExceeded("task_or_project_budget")
            db.execute("INSERT INTO p_calls(request_id,run_id,provider,fingerprint,operation,attempt,state,reserved,currency,price_version,started,epoch) VALUES(?,?,?,?,?,?,'sent',?,?,?,?,?)",
                       (request.request_id, run_id, provider, fingerprint, request.operation, attempt, reserved, currency, price_version, time.time(), row["epoch"]))

    def settle(self, request_id, response: ModelResponse | None, error=None, usage: ModelUsage | None=None):
        if response:
            usage = response.usage
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM p_calls WHERE request_id=?", (request_id,)).fetchone()
            if not row or row["state"] not in {"sent", "unknown"}:
                return
            actual = usage.actual_cost if usage else None
            if not db.execute("SELECT 1 FROM p_runs WHERE run_id=?",(row["run_id"],)).fetchone():
                response,error=None,"task_deleted"
            if row["currency"] and usage and usage.currency != row["currency"]:
                actual, error, response = None, "settlement_currency_mismatch", None
            state = "succeeded" if response else "failed"
            if actual is None:
                state = "unknown"
            db.execute("UPDATE p_calls SET state=?,actual=?,response=?,error=?,finished=? WHERE request_id=?",
                       (state, actual, canonical(response) if response else None, error, time.time(), request_id))

    def cached(self, run_id, fingerprint):
        with self.connect() as db:
            row = db.execute("SELECT response FROM p_calls WHERE run_id=? AND fingerprint=? AND state='succeeded' ORDER BY rowid DESC LIMIT 1", (run_id, fingerprint)).fetchone()
        return ModelResponse.model_validate_json(row[0]) if row and row[0] else None

    def calls(self, run_id):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM p_calls WHERE run_id=? ORDER BY started", (run_id,))]

    def usage(self, run_id):
        calls = self.calls(run_id)
        totals = {}
        for r in calls:
            key = r["currency"] or "SIMULATED"
            group = totals.setdefault(key, {"known_cost": 0., "retained_reservations": 0., "unknown_calls": 0})
            group["known_cost"] += r["actual"] or 0
            if r["actual"] is None:
                group["unknown_calls"] += 1
                group["retained_reservations"] += r["reserved"]
        return {"model_calls": len(calls), "by_currency": totals,
                "entries": [{k: v for k, v in r.items() if k != "response"} for r in calls]}

    def _version(self, db, version_id, owner=None):
        sql = "SELECT payload FROM p_versions WHERE version_id=?"
        args = [version_id]
        if owner is not None:
            sql += " AND owner=?"
            args.append(owner)
        row = db.execute(sql, args).fetchone()
        if not row:
            raise KeyError("版本不存在")
        return ProductVersion.model_validate_json(row[0])

    def version(self, version_id, owner=None):
        with self.connect() as db:
            return self._version(db, version_id, owner)

    def versions(self, run_id):
        with self.connect() as db:
            return [ProductVersion.model_validate_json(r[0]) for r in db.execute("SELECT payload FROM p_versions WHERE run_id=? ORDER BY rowid", (run_id,))]

    def latest_candidate(self,run_id,constraint_hash):
        with self.connect() as db:
            rows=db.execute("SELECT payload FROM p_versions WHERE run_id=? AND commit_key NOT LIKE 'import:%' ORDER BY rowid DESC",(run_id,)).fetchall()
        return next((v for row in rows if (v:=ProductVersion.model_validate_json(row[0])).constraint_hash==constraint_hash),None)

    def commit(self, run_id, token, content: Content, parent_id: str | None, changes, commit_key):
        # Callers validate the complete content before this sole content writer.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._guard(db, run_id, token)
            existing = db.execute("SELECT payload FROM p_versions WHERE run_id=? AND commit_key=?", (run_id, commit_key)).fetchone()
            if existing:
                return ProductVersion.model_validate_json(existing[0])
            task = TaskSpec.model_validate_json(row["task"])
            if content.conditions != task.conditions:
                raise ValueError("提交内容与当前教学条件不一致")
            if parent_id:
                self._version(db, parent_id, row["owner"])
            if row["head"] and parent_id != row["head"]:
                # A resumed run may deliberately fork from its explicit original base.
                if row["resume_count"] == 0 or parent_id != task.base_version_id:
                    raise ValueError("基础版本已过期")
            version = ProductVersion(version_id=ident("v"), run_id=run_id, parent_version_id=parent_id,
                content_hash=digest(content), constraint_hash=digest(task), config_hash=digest(json.loads(row["config"])), content=content, changes=changes)
            db.execute("INSERT INTO p_versions VALUES(?,?,?,?,?)", (version.version_id, run_id, row["owner"], commit_key, canonical(version)))
            db.execute("UPDATE p_runs SET head=?,teacher_status='not_reviewed' WHERE run_id=?", (version.version_id, run_id))
        return version

    def workset(self, run_id, work_id, payload):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM p_runs WHERE run_id=?",(run_id,)).fetchone():
                raise RunClosed("工作集合所属任务已删除")
            existing = db.execute("SELECT payload FROM p_worksets WHERE work_id=?", (work_id,)).fetchone()
            if existing and existing[0] != canonical(payload):
                raise ValueError("工作集合版本冲突")
            db.execute("INSERT OR IGNORE INTO p_worksets VALUES(?,?,?)", (work_id, run_id, canonical(payload)))

    def report(self, run_id, token, work_id, report: ReviewReport):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._guard(db, run_id, token)
            version = self._version(db, report.version_id, row["owner"])
            if version.run_id != run_id or version.content_hash != report.content_hash or version.constraint_hash != digest(json.loads(row["task"])):
                raise ValueError("过期评审或指纹不匹配")
            prior = db.execute("SELECT payload FROM p_reports WHERE run_id=? AND work_id=?", (run_id,work_id)).fetchone()
            if prior and prior[0] != canonical(report):
                raise ValueError("不可覆盖原评审")
            db.execute("INSERT OR IGNORE INTO p_reports VALUES(?,?,?,?,?)", (ident("report"), run_id, report.version_id, work_id, canonical(report)))

    def reports(self, run_id, version_id=None):
        with self.connect() as db:
            sql, args = "SELECT payload FROM p_reports WHERE run_id=?", [run_id]
            if version_id:
                sql += " AND version_id=?"
                args.append(version_id)
            return [ReviewReport.model_validate_json(r[0]) for r in db.execute(sql + " ORDER BY rowid", args)]

    def event(self, run_id, kind, payload):
        with self.connect() as db:
            db.execute("INSERT INTO p_events(run_id,kind,payload,created_at) SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM p_runs WHERE run_id=?)",
                       (run_id, kind, canonical(payload), time.time(),run_id))

    def events(self, run_id):
        with self.connect() as db:
            return [dict(r) | {"payload": json.loads(r["payload"])} for r in db.execute("SELECT * FROM p_events WHERE run_id=? ORDER BY seq", (run_id,))]

    def save_delivery(self, delivery: ProductDelivery):
        delivery_id = "delivery-" + digest(delivery)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(db, delivery.run_id)
            except KeyError:
                raise RunClosed("交付所属任务已删除") from None
            if row["status"] != delivery.run_status or row["status"] in {"running", "queued"}:
                raise RunClosed("交付状态不匹配")
            if row["head"] != delivery.version.version_id:
                raise RunClosed("交付稿与已提交当前稿不一致，拒绝旧 worker 结果")
            if delivery.version.constraint_hash != digest(json.loads(row["task"])):
                raise ValueError("交付条件已失效")
            db.execute("INSERT OR IGNORE INTO p_deliveries VALUES(?,?,?)", (delivery_id, delivery.run_id, canonical(delivery)))
        return delivery_id

    def delivery(self, run_id):
        with self.connect() as db:
            row = self._row(db, run_id)
            rows = db.execute("SELECT delivery_id,payload FROM p_deliveries WHERE run_id=? ORDER BY rowid DESC", (run_id,)).fetchall()
            for saved in rows:
                d = ProductDelivery.model_validate_json(saved[1])
                if d.version.constraint_hash == digest(json.loads(row["task"])):
                    return saved[0], d
        return None, None

    def export_result(self, delivery_id, run_id, format, data: bytes | None, error=None):
        import hashlib
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM p_deliveries d JOIN p_runs r ON r.run_id=d.run_id WHERE d.delivery_id=? AND d.run_id=?",(delivery_id,run_id)).fetchone():
                return False
            db.execute("INSERT INTO p_exports VALUES(?,?,?,?,?,?,?) ON CONFLICT(delivery_id,format) DO UPDATE SET status=excluded.status,data=excluded.data,sha256=excluded.sha256,error=excluded.error",
                       (delivery_id, run_id, format, "succeeded" if data else "failed", data, hashlib.sha256(data).hexdigest() if data else None, error))
        return True

    def exports(self, run_id):
        delivery_id, _ = self.delivery(run_id)
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT format,status,sha256,error FROM p_exports WHERE delivery_id=?", (delivery_id,))]

    def download(self, run_id, owner, format):
        self.read(run_id, owner)
        delivery_id, _ = self.delivery(run_id)
        with self.connect() as db:
            row = db.execute("SELECT data FROM p_exports WHERE delivery_id=? AND format=? AND status='succeeded'", (delivery_id, format)).fetchone()
        if not row:
            raise KeyError("文件未就绪")
        return row[0]

    def save_upload(self, owner, data, parsed: ParsedDocument):
        with self.connect() as db:
            db.execute("INSERT INTO p_uploads VALUES(?,?,?,?,?)", (parsed.source_id, owner, data, canonical(parsed), time.time()))

    def upload(self, source_id, owner):
        with self.connect() as db:
            row = db.execute("SELECT parsed FROM p_uploads WHERE source_id=? AND owner=?", (source_id, owner)).fetchone()
        if not row:
            raise KeyError("原件不存在")
        return ParsedDocument.model_validate_json(row[0])

    def confirm(self, run_id, owner):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, run_id, owner)
            if row["status"] not in {"completed", "stopped"} or not row["head"]:
                raise ValueError("仅已交付正文可确认")
            db.execute("UPDATE p_runs SET teacher_status='confirmed' WHERE run_id=?", (run_id,))
            db.execute("INSERT INTO p_events(run_id,kind,payload,created_at) VALUES(?,?,?,?)", (run_id,"teacher_confirmed",canonical({"owner":owner,"version_id":row["head"]}),time.time()))

    def delete(self, run_id, owner):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, run_id, owner)
            if row["status"] in {"running", "queued"}:
                raise ValueError("请先取消任务后删除")
            ids = [r[0] for r in db.execute("SELECT version_id FROM p_versions WHERE run_id=?", (run_id,))]
            for dependent in db.execute("SELECT task FROM p_runs WHERE owner=? AND run_id<>?",(owner,run_id)):
                if json.loads(dependent[0]).get("base_version_id") in ids:
                    raise ValueError("请先删除引用此版本的任务，以保留基础稿关系")
            for version_row in db.execute("SELECT run_id,payload FROM p_versions WHERE owner=? AND run_id<>?", (owner,run_id)):
                if json.loads(version_row["payload"])["parent_version_id"] in ids:
                    raise ValueError("请先删除从此稿衍生的任务，以保留版本关系")
            for table in ("p_exports","p_deliveries","p_reports","p_worksets","p_events","p_versions","p_revisions"):
                db.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
            # Retain monetary accounting without content, so deleting cannot refund budget.
            db.execute("UPDATE p_calls SET response=NULL,error='task_deleted' WHERE run_id=?", (run_id,))
            db.execute("DELETE FROM p_runs WHERE run_id=?", (run_id,))
            task = json.loads(row["task"])
            source_id = task.get("source_id")
            if source_id:
                referenced = any(json.loads(r[0]).get("source_id") == source_id for r in db.execute("SELECT task FROM p_runs WHERE owner=?", (owner,)))
                if not referenced:
                    db.execute("DELETE FROM p_uploads WHERE source_id=? AND owner=?", (source_id,owner))

    def backup(self, target: str | Path):
        target = Path(target)
        if target.resolve() == self.path.resolve() or target.exists():
            raise ValueError("备份目标必须为新的文件")
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db, sqlite3.connect(target) as dest:
            db.backup(dest)
        return target
