"""Reproducible, synthetic ProductService acceptance; never calls a paid provider.

Run ``python -m lesson_agent.product_evaluation --output runtime/acceptance-v2``.
The case catalogue is deliberately source controlled. Passing is engineering
evidence, never a teaching-quality score or a real-provider speed measurement.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import hashlib
from importlib.metadata import PackageNotFoundError, version as package_version
import json
from pathlib import Path
import platform
import sqlite3
import sys
import time
import uuid

from .contracts import digest
from .product_contracts import Conditions, ProductConfig, Protection, TaskSpec
from .product_mock import MockProductProvider
from .product_rules import blueprint_errors, structure
from .product_service import ProductService
from .product_store import ProductStore


# Each scenario has an explicit original-document group, even if no document is
# uploaded. Related variants must stay in one group for future train/test splits.
_CASE_ROWS = (
    ("E01", "water-baseline", "ordinary_new", "普通新建：四调用、四维检查、三个文件、待教师复核"),
    ("E02", "reading-missing", "missing_information", "缺学情与资料：记录缺口，不冒充已完成语义检查"),
    ("E03", "ratio-known", "known_information", "已提供合成资料：条件与来源原样冻结"),
    ("E04", "water-baseline", "replace_profile_provider", "替换模拟后端与科学配置，仍保留模拟标签"),
    ("E05", "ratio-multisession", "complex_sessions", "两课时复杂路径：时间精确、执行蓝图语义检查"),
    ("E06", "blueprint-bounded", "bounded_blueprint_revision", "错误蓝图只修订一轮，停止且不提交无效正文"),
    ("E07", "water-baseline", "explicit_old_version", "已有新分支时，继续明确旧版本而非静默取最新"),
    ("E08", "water-baseline", "exact_preservation", "局部提问补丁仅改一叶，其他原样保护"),
    ("E09", "water-baseline", "structure_preservation", "结构保护允许文字更新，保持块标识和组织"),
    ("E10", "water-baseline", "semantic_preservation", "模拟检查不能确认语义保留，明确待复核"),
    ("E11", "water-baseline", "protection_conflict", "允许范围全被原样保护：零调用等待输入"),
    ("E12", "water-baseline", "condition_conflict", "新课时与条件保护冲突：零调用等待输入"),
    ("E13", "water-baseline", "missing_design_authority", "变更课时但未授权整体设计：零调用等待输入"),
    ("E14", "water-baseline", "resume_with_authority", "补足整体授权后续跑，使用新课时和同一基础稿"),
    ("E15", "water-baseline", "out_of_scope_patch", "模拟模型越权补丁被拒绝，无新版本"),
    ("E16", "water-baseline", "stale_patch_hash", "模拟模型错误基础哈希被拒绝，无新版本"),
    ("E17", "water-baseline", "unlocatable_scope", "不存在的允许路径在模型调用前失败"),
    ("E18", "invalid-inputs", "invalid_input", "缺必填、非法时长、未指定历史版本输入被拒绝"),
    ("E19", "identity-isolation", "idempotency_isolation", "重复提交幂等；跨身份任务、版本、文件、写操作隔离"),
    ("E20", "water-baseline", "call_budget", "调用数预算耗尽保留首稿，检查不足不标达标"),
    ("E21", "water-baseline", "cancel_queued", "排队取消：零请求、零提交"),
    ("E22", "water-baseline", "cancel_inflight", "在途取消：保存零成本用量，禁止后续提交"),
    ("E23", "water-baseline", "docx_export_recovery", "生成文件重新导入并定位；导出失败后仅重试文件"),
    ("E24", "water-baseline", "terminal_delivery_recovery", "正文已终结但交付失败：新服务从持久状态恢复，零新增调用"),
)
CASE_DEFINITIONS = tuple({"case_id": key, "original_document_id": group,
                          "scenario": scenario, "expectation": expectation,
                          "source": "synthetic", "teacher_review": "draft"}
                         for key, group, scenario, expectation in _CASE_ROWS)


class EvaluationMock(MockProductProvider):
    """Only deterministic offline faults; no real credentials or transports."""
    def __init__(self, name="mock-a"):
        super().__init__(name, delay=.005)
        self.fault = None
        self.entered = None
        self.release = None

    async def generate(self, request, permit=None):
        if self.entered is not None:
            self.entered.set()
            await self.release.wait()
        response = await super().generate(request, permit)
        output = json.loads(json.dumps(response.output))
        if self.fault == "blueprint" and request.operation == "blueprint":
            output["activities"][0]["minutes"] += 1
        elif self.fault == "outside" and request.operation == "patch":
            output["operations"][0].update(path="/blocks/1/question",
                before=request.input["base"]["content"]["blocks"][1]["question"])
        elif self.fault == "stale" and request.operation == "patch":
            output["base_content_hash"] = "0" * 64
        return response.model_copy(update={"output": output})


class ObservedStore(ProductStore):
    """Record actual successful persistence boundaries using a monotonic clock."""
    def __init__(self, path):
        super().__init__(path)
        self.origins = {}
        self.milestones = {}
        self.required_rules = set()
        self.fail_export_once = set()
        self.fail_delivery_once = False

    def start(self, run_id):
        self.origins[run_id] = time.perf_counter()
        self.milestones[run_id] = {}

    def mark(self, run_id, key):
        if run_id in self.origins:
            self.milestones[run_id].setdefault(key,
                round((time.perf_counter() - self.origins[run_id]) * 1000, 3))

    def commit(self, run_id, *args, **kwargs):
        result = super().commit(run_id, *args, **kwargs)
        self.mark(run_id, "first_draft_persisted_ms")
        return result

    def report(self, run_id, token, work_id, report):
        result = super().report(run_id, token, work_id, report)
        covered = {item.rule_id for saved in self.reports(run_id, report.version_id)
                   for item in saved.items}
        if self.required_rules and covered >= self.required_rules:
            self.mark(run_id, "required_reviews_persisted_ms")
        return result

    def export_result(self, delivery_id, run_id, format, data, error=None):
        if data and format in self.fail_export_once:
            self.fail_export_once.remove(format)
            raise OSError("synthetic_export_failure")
        result = super().export_result(delivery_id, run_id, format, data, error)
        if {item["format"] for item in self.exports(run_id)
                if item["status"] == "succeeded"} == {"json", "md", "docx"}:
            self.mark(run_id, "all_files_persisted_ms")
        return result

    def save_delivery(self, delivery):
        if self.fail_delivery_once:
            self.fail_delivery_once = False
            raise OSError("synthetic_after_finish_crash")
        return super().save_delivery(delivery)


def synthetic_conditions(**updates):
    return Conditions.model_validate({"subject": "科学", "grade": "五年级",
        "topic": "水的变化（工程合成样例）", "session_minutes": [45], **updates})


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def code_hashes():
    root = Path(__file__).resolve().parent.parent
    paths = list((root / "lesson_agent").glob("*.py"))
    paths.extend([root / "tests/test_product_evaluation.py", root / "docs/engineering-cases.md"])
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(paths) if path.is_file()}


def dependency_versions():
    result = {}
    for name in ("pydantic", "httpx", "fastapi", "uvicorn"):
        try:
            result[name] = package_version(name)
        except PackageNotFoundError:
            result[name] = "not_installed"
    return result


class Evaluation:
    def __init__(self, output, database):
        self.output = Path(output)
        self.database = Path(database)
        self.owner = "synthetic-evaluation-" + uuid.uuid4().hex
        self.providers = {name: EvaluationMock(name) for name in ("mock-a", "mock-b")}
        self.service = ProductService(self.database, providers=self.providers)
        self.store = ObservedStore(self.database)
        self.service.store = self.store
        self.store.required_rules = {rule["rule_id"] for rule in self.service.registry.resolve(ProductConfig())[1]}
        self.runs = []
        self.case_runs = []
        self.checks = []
        self.base = None
        self.input_groups = {}
        self.current_case = None
        self.current_group = None

    def check(self, condition, assertion, evidence=None):
        self.checks.append({"assertion": assertion, "passed": bool(condition), "evidence": evidence})
        if not condition:
            raise AssertionError(assertion)

    def rejected(self, exception, action, assertion):
        try:
            action()
        except exception as exc:
            self.check(True, assertion, {"exception": type(exc).__name__, "message": str(exc)[:500]})
        else:
            self.check(False, assertion)

    def create(self, task=None, config=None, key=None, owner=None):
        owner = owner or self.owner
        task = task or TaskSpec(conditions=synthetic_conditions())
        # Configuration/identity/fault changes do not make a duplicate source
        # independent. Reject a split error before creating or sending a task.
        if self.current_group is not None:
            input_hash = digest(task)
            previous = self.input_groups.get(input_hash)
            self.check(previous is None or previous["original_document_id"] == self.current_group,
                "identical_frozen_input_stays_in_one_original_group", {"task_sha256": input_hash,
                 "original_document_id": self.current_group,
                 "previous_group": previous["original_document_id"] if previous else None})
            saved = self.input_groups.setdefault(input_hash, {"original_document_id": self.current_group, "case_ids": []})
            if self.current_case not in saved["case_ids"]:
                saved["case_ids"].append(self.current_case)
        run_id = self.service.create(owner, task,
                                     config or ProductConfig(), key)
        if run_id not in self.runs:
            self.runs.append(run_id)
        if run_id not in self.case_runs:
            self.case_runs.append(run_id)
        self.store.start(run_id)
        return run_id

    async def generate(self, task=None, config=None):
        run_id = self.create(task, config)
        await self.service.execute(run_id)
        return run_id, self.service.summary(run_id, self.owner)

    def patch_task(self, **updates):
        if self.base is None:
            raise AssertionError("E01 shared synthetic baseline is unavailable")
        value = {"mode": "history_optimize", "conditions": self.base.content.conditions,
                 "base_version_id": self.base.version_id, "intent": "为已有提问补充更具体的操作提示",
                 "allowed_paths": ["/blocks/0/question"], **updates}
        return TaskSpec.model_validate(value)

    def completed(self, summary, calls=None, route=None):
        self.check(summary["status"] == "completed", "run_completed", summary["reason"])
        self.check(summary["check_status"] == "incomplete", "mock_never_semantic_pass")
        self.check(summary["teacher_status"] == "not_reviewed", "teacher_review_not_fabricated")
        self.check(summary["delivery"]["model_mode"] == "simulated", "delivery_label_simulated")
        if calls is not None:
            self.check(summary["usage"]["model_calls"] == calls, "expected_call_count", summary["usage"]["model_calls"])
        if route is not None:
            self.check(summary["route"]["path"] == route, "expected_route", summary["route"])
        self.check({e["format"] for e in summary["exports"] if e["status"] == "succeeded"}
                   == {"json", "md", "docx"}, "all_formats_ready")

    async def scenario(self, case_id):
        s, st = self.service, self.store
        if case_id in {"E01", "E02", "E03", "E04", "E05"}:
            conditions, config = synthetic_conditions(), ProductConfig()
            if case_id == "E02":
                conditions = synthetic_conditions(subject="语文", grade="六年级", topic="阅读证据（合成）")
            if case_id == "E03":
                conditions = synthetic_conditions(subject="数学", topic="比例（合成）",
                    learner_information="合成学情：能读表，需要练习解释依据", resources=["纸", "笔"],
                    sources=[{"title": "合成材料", "text": "仅用于接口验收，不是教材摘录。"}],
                    requirements=["逐人写出解释依据"])
            if case_id == "E04":
                config = ProductConfig(provider="mock-b", profile_id="science-trial")
            if case_id == "E05":
                conditions = synthetic_conditions(subject="数学", topic="比例（合成）", session_minutes=[40, 35])
            rid, summary = await self.generate(TaskSpec(conditions=conditions), config)
            self.completed(summary, 5 if case_id == "E05" else 4, "complex" if case_id == "E05" else "standard")
            version = st.versions(rid)[-1]
            self.check(version.content.conditions == conditions, "conditions_frozen_exactly")
            self.check({i["dimension"] for report in summary["reports"] for i in report["items"]}
                       == {"R1", "R2", "R3", "R4"}, "four_dimensions_present")
            context = next(e["payload"]["context"] for e in summary["events"] if e["kind"] == "context_frozen")
            if case_id in {"E01", "E02"}:
                self.check(len(context["missing"]) == 3 and bool(version.content.source_gaps), "missing_information_disclosed")
            if case_id == "E01":
                self.base = version
            if case_id == "E03":
                self.check(not context["missing"], "provided_material_not_marked_missing")
            if case_id == "E04":
                self.check(all(c["provider"] == "mock-b" for c in st.calls(rid)), "replacement_provider_used")
                self.check(summary["config"]["profile_id"] == "science-trial", "replacement_profile_frozen")
            if case_id == "E05":
                self.check(not blueprint_errors(version.content.blueprint, conditions), "per_session_design_integrity")
                self.check(any(c["operation"] == "blueprint_review" for c in st.calls(rid)), "complex_semantic_check_requested")
        elif case_id == "E06":
            self.providers["mock-a"].fault = "blueprint"
            rid, summary = await self.generate(TaskSpec(conditions=synthetic_conditions(session_minutes=[30, 35, 40])))
            self.check(summary["status"] == "failed", "invalid_blueprint_stops", summary["reason"])
            self.check(summary["revision_count"] == 1 and summary["usage"]["model_calls"] == 2, "bounded_single_blueprint_revision")
            self.check(not summary["versions"], "invalid_blueprint_not_committed")
        elif case_id == "E07":
            _, child = await self.generate(self.patch_task())
            self.completed(child, 3, "local_patch")
            rid, fork = await self.generate(self.patch_task(intent="从明确旧稿再加入独立提示"))
            self.completed(fork, 3, "local_patch")
            self.check(st.versions(rid)[-1].parent_version_id == self.base.version_id
                       != child["versions"][-1]["version_id"], "explicit_old_parent_selected")
            self.check(st.version(self.base.version_id) == self.base, "original_version_immutable")
        elif case_id in {"E08", "E09", "E10"}:
            kind = {"E08": "exact", "E09": "structure", "E10": "semantic"}[case_id]
            path = "/blocks/1" if kind == "exact" else "/blocks/0"
            rid, summary = await self.generate(self.patch_task(protections=[Protection(kind=kind, path=path)]))
            self.completed(summary, 3, "local_patch")
            final = st.versions(rid)[-1]
            self.check([op.path for op in final.changes] == ["/blocks/0/question"], "one_authorized_leaf_changed")
            if kind == "exact":
                self.check(final.content.blocks[1] == self.base.content.blocks[1], "exact_content_preserved")
            elif kind == "structure":
                self.check(structure(final.content.blocks[0].model_dump(mode="json")) ==
                           structure(self.base.content.blocks[0].model_dump(mode="json")), "structure_preserved")
            else:
                self.check("语义保留待复核" in summary["delivery"]["unresolved"], "semantic_preservation_unverified")
        elif case_id in {"E11", "E12", "E13", "E14"}:
            changed = synthetic_conditions(session_minutes=[35])
            updates = {"conditions": changed} if case_id != "E11" else {}
            if case_id == "E11":
                updates["protections"] = [Protection(kind="exact", path="/blocks/0/question")]
            if case_id == "E12":
                updates["protections"] = [Protection(kind="exact", path="/conditions/session_minutes")]
            rid, summary = await self.generate(self.patch_task(**updates))
            self.check(summary["status"] == "waiting_input" and summary["usage"]["model_calls"] == 0,
                       "conflict_waits_before_model", summary["reason"])
            if case_id == "E14":
                s.resume(rid, self.owner, changed.model_dump(), allowed_paths=("/blocks", "/blueprint"), design_change_authorized=True)
                await s.execute(rid)
                resumed = s.summary(rid, self.owner)
                self.completed(resumed, 5, "complex")
                self.check(resumed["resume_count"] == 1 and st.versions(rid)[-1].content.conditions == changed,
                           "resume_applies_current_conditions")
                self.check(st.versions(rid)[-1].parent_version_id == self.base.version_id, "resume_keeps_explicit_base")
        elif case_id in {"E15", "E16", "E17"}:
            self.providers["mock-a"].fault = {"E15": "outside", "E16": "stale"}.get(case_id)
            task = self.patch_task(allowed_paths=["/blocks/999/question"]) if case_id == "E17" else self.patch_task()
            rid, summary = await self.generate(task)
            expected = {"E15": "patch_outside_authorization", "E16": "patch_base_mismatch", "E17": "定位不存在"}[case_id]
            self.check(summary["status"] == "failed" and expected in summary["reason"], "unsafe_patch_rejected", summary["reason"])
            self.check(not st.versions(rid), "rejected_patch_no_new_version")
            self.check(summary["usage"]["model_calls"] == (0 if case_id == "E17" else 1), "rejection_call_bound")
        elif case_id == "E18":
            before = len(st.list_tasks(self.owner))
            self.rejected(ValueError, lambda: s.create(self.owner, {"conditions": {"grade": "五", "topic": "合成"}}), "required_subject_rejected")
            self.rejected(ValueError, lambda: s.create(self.owner, {"conditions": {**synthetic_conditions().model_dump(), "session_minutes": [0]}}), "invalid_minutes_rejected")
            self.rejected(ValueError, lambda: TaskSpec(mode="history_optimize", conditions=synthetic_conditions(), intent="没有版本"), "missing_version_rejected")
            self.check(len(st.list_tasks(self.owner)) == before, "invalid_inputs_not_queued")
        elif case_id == "E19":
            task = TaskSpec(conditions=synthetic_conditions(topic="身份隔离合成样例"))
            rid = self.create(task, key="idempotency")
            self.check(self.create(task, key="idempotency") == rid, "same_owner_same_key_reuses_task")
            other_owner = self.owner + "-other"
            other = self.create(task, key="idempotency", owner=other_owner)
            self.check(other != rid, "idempotency_scoped_by_owner")
            self.rejected(ValueError, lambda: s.create(self.owner, TaskSpec(conditions=synthetic_conditions()), key="idempotency"), "changed_input_same_key_rejected")
            st.cancel(other, other_owner)
            await s.execute(rid)
            vid = st.versions(rid)[-1].version_id
            for label, operation in (("read", lambda: st.read(rid, other_owner)),
                                     ("version", lambda: st.version(vid, other_owner)),
                                     ("download", lambda: st.download(rid, other_owner, "docx")),
                                     ("cancel", lambda: st.cancel(rid, other_owner)),
                                     ("delete", lambda: st.delete(rid, other_owner))):
                self.rejected(KeyError, operation, "cross_owner_" + label + "_rejected")
        elif case_id == "E20":
            rid, summary = await self.generate(config=ProductConfig(max_calls=2))
            self.check(summary["usage"]["model_calls"] == 2, "call_budget_never_exceeded")
            self.check(bool(summary["versions"]) and summary["check_status"] == "incomplete", "budget_keeps_draft_without_semantic_pass")
            self.check(not summary["reports"] and any(e["kind"] == "review_incomplete" for e in summary["events"]), "missing_reviews_visible")
        elif case_id == "E21":
            rid = self.create()
            st.cancel(rid, self.owner)
            await s.execute(rid)
            self.check(st.read(rid)["status"] == "cancelled" and not st.calls(rid) and not st.versions(rid), "queued_cancel_has_no_side_effects")
        elif case_id == "E22":
            mock = self.providers["mock-a"]
            mock.entered, mock.release = asyncio.Event(), asyncio.Event()
            rid = self.create()
            pending = asyncio.create_task(s.execute(rid))
            try:
                await asyncio.wait_for(mock.entered.wait(), timeout=5)
                st.cancel(rid, self.owner)
            finally:
                mock.release.set()
                await pending
            self.check(st.read(rid)["status"] == "cancelled" and not st.versions(rid), "inflight_cancel_blocks_commit")
            self.check(len(st.calls(rid)) == 1 and st.calls(rid)[0]["actual"] == 0, "inflight_usage_retained_zero_cost")
        elif case_id == "E23":
            raw = st.download(self.base.run_id, self.owner, "docx")
            parsed = s.upload(self.owner, raw, "synthetic-original.docx")
            self.check(bool(parsed.locator_map) and bool(parsed.blocks), "import_has_explicit_source_and_locators")
            self.check(st.upload(parsed.source_id, self.owner) == parsed, "parsed_source_persisted")
            st.fail_export_once.add("docx")
            rid, summary = await self.generate(TaskSpec(mode="upload_optimize", source_id=parsed.source_id,
                conditions=synthetic_conditions(), intent="为首段增加合成说明", allowed_paths=("/blocks/0/text",)))
            self.check(summary["status"] == "completed", "import_optimization_completed", summary["reason"])
            self.check(next(e for e in summary["exports"] if e["format"] == "docx")["status"] == "failed", "one_export_failure_visible")
            self.check(bool(st.download(rid, self.owner, "json")) and bool(st.download(rid, self.owner, "md")), "other_exports_survive")
            calls, versions = len(st.calls(rid)), len(st.versions(rid))
            s.export(rid, ("docx",))
            self.check(bool(st.download(rid, self.owner, "docx")), "docx_retry_succeeded")
            self.check((len(st.calls(rid)), len(st.versions(rid))) == (calls, versions), "export_retry_no_regeneration")
        elif case_id == "E24":
            rid = self.create()
            st.fail_delivery_once = True
            try:
                await s.execute(rid)
            except OSError as exc:
                self.check(str(exc) == "synthetic_after_finish_crash", "injected_crash_observed")
            else:
                self.check(False, "injected_crash_observed")
            self.check(st.read(rid)["status"] == "completed" and st.delivery(rid)[1] is None, "terminal_state_precedes_delivery")
            before = len(st.calls(rid))
            fresh_mock = EvaluationMock()
            restarted = ProductService(self.database, providers={"mock-a": fresh_mock})
            await restarted.execute(rid)
            recovered = restarted.summary(rid, self.owner)
            self.completed(recovered, before, "standard")
            self.check(not fresh_mock.requests and len(st.calls(rid)) == before, "restart_recovery_zero_new_requests")
            self.check(any(e["kind"] == "delivery_recovered" for e in recovered["events"]), "delivery_recovery_audited")
        else:
            raise ValueError("unknown scenario: " + case_id)

    def save_runs(self, run_ids):
        paths = []
        for rid in run_ids:
            # Never enumerate other owners or fetch pre-existing uploads. All ids
            # here were created by this Evaluation instance.
            row = self.store.read(rid)
            snapshot = self.service.summary(rid, row["owner"])
            snapshot["calls"] = self.store.calls(rid)
            snapshot["timing"] = self.store.milestones.get(rid, {})
            path = self.output / "runs" / (rid + ".json")
            write_json(path, snapshot)
            paths.append(path.relative_to(self.output).as_posix())
        return paths

    async def run_case(self, definition):
        self.case_runs, self.checks = [], []
        self.current_case, self.current_group = definition["case_id"], definition["original_document_id"]
        started = time.perf_counter()
        error = None
        try:
            await self.scenario(definition["case_id"])
            self.check(bool(self.checks), "scenario_executed_assertions")
        except Exception as exc:
            error = {"type": type(exc).__name__, "message": str(exc)[:1000]}
        finally:
            for provider in self.providers.values():
                provider.fault = provider.entered = provider.release = None
            self.store.fail_export_once.clear()
            self.store.fail_delivery_once = False
        result = {**definition, "passed": error is None, "assertions": self.checks,
                  "error": error, "run_ids": self.case_runs[:],
                  "elapsed_ms": round((time.perf_counter() - started) * 1000, 3)}
        try:
            result["run_artifacts"] = self.save_runs(self.case_runs)
        except Exception as exc:
            result.update(passed=False, artifact_error={"type": type(exc).__name__, "message": str(exc)[:500]})
        result["usage"] = {rid: self.store.usage(rid) for rid in self.case_runs}
        write_json(self.output / "cases" / (definition["case_id"] + ".json"), result)
        return result

    async def compare(self):
        """One paired engineering sample; insufficient for latency inference."""
        self.case_runs, self.checks = [], []
        self.current_case, self.current_group = "paired-comparison", "paired-generation"
        task = TaskSpec(conditions=synthetic_conditions(topic="同输入配对实验（工程合成）"))
        standard = ProductConfig(max_calls=12, revision_rounds=2, budgets={})
        results = []
        error = None
        try:
            for name, enabled in (("standard", False), ("single_call_experiment", True)):
                config = standard.model_copy(update={"single_call_experiment": enabled})
                rid, summary = await self.generate(task, config)
                self.completed(summary, 3 if enabled else 4, "standard")
                milestones = self.store.milestones[rid]
                times = [milestones.get(key) for key in ("first_draft_persisted_ms", "required_reviews_persisted_ms", "all_files_persisted_ms")]
                self.check(all(value is not None for value in times) and times == sorted(times), "three_ordered_persistence_milestones", milestones)
                coverage = sorted(i["rule_id"] for report in summary["reports"] for i in report["items"])
                results.append({"variant": name, "run_id": rid, "task_hash": digest(task),
                    "config": config.model_dump(mode="json"), "profile_hash": digest(self.service.configuration_snapshot(config)["profile"]),
                    "rules_hash": digest(self.service.configuration_snapshot(config)["rules"]),
                    "timing_ms_from_execution_start": milestones, "model_calls": summary["usage"]["model_calls"],
                    "operations": dict(Counter(call["operation"] for call in self.store.calls(rid))),
                    "revision_count": summary["revision_count"], "check_status": summary["check_status"],
                    "unresolved": summary["delivery"]["unresolved"], "review_rule_ids": coverage,
                    "usage": summary["usage"]})
            a, b = results
            comparable = lambda value: {key: item for key, item in value["config"].items() if key != "single_call_experiment"}
            self.check(comparable(a) == comparable(b) and a["task_hash"] == b["task_hash"], "same_input_and_resource_limits")
            self.check(a["review_rule_ids"] == b["review_rule_ids"] and a["rules_hash"] == b["rules_hash"], "same_required_reviews")
            self.check(a["operations"].get("review") == b["operations"].get("review") == 2, "same_two_review_calls")
        except Exception as exc:
            error = {"type": type(exc).__name__, "message": str(exc)[:1000]}
        return {"source": "synthetic", "teacher_review": "draft", "mode": "simulated",
            "passed": error is None, "error": error, "assertions": self.checks,
            "paired_sample_count": 1, "execution_order": "standard_then_single",
            "results": results, "run_artifacts": self.save_runs(self.case_runs),
            "conclusion": "仅验证本地模拟调用结构：合并生成仍保留相同后置检查。耗时含 SQLite 与 DOCX 本地操作，不代表真实模型速度。",
            "real_quality_evidence": "insufficient", "real_speed_evidence": "insufficient",
            "default_enabled": False, "recommendation": "keep_disabled_pending_real_and_teacher_evidence"}


async def run_evaluation(output, database=None, command=None):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    database = Path(database).resolve() if database else output / "evaluation.sqlite3"
    evaluation = Evaluation(output, database)
    hashes_before = code_hashes()
    write_json(output / "case-definitions.json", CASE_DEFINITIONS)
    cases = [await evaluation.run_case(definition) for definition in CASE_DEFINITIONS]
    comparison = await evaluation.compare()
    usage = [evaluation.store.usage(rid) for rid in evaluation.runs]
    entries = [entry for value in usage for entry in value["entries"]]
    zero_cost = all(entry["actual"] == 0 and entry["reserved"] == 0 and entry["currency"] is None for entry in entries)
    hashes_after = code_hashes()
    report = {
        "schema_version": "product-engineering-evaluation-1", "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "evaluation_id": evaluation.owner, "source": "synthetic", "teacher_review": "draft", "model_mode": "simulated",
        "command": command or [sys.executable, "-m", "lesson_agent.product_evaluation", "--output", str(output), "--db", str(database)],
        "output_directory": str(output), "database": str(database),
        "environment": {"python": sys.version, "platform": platform.platform(), "sqlite": sqlite3.sqlite_version,
                        "packages": dependency_versions()},
        "code_sha256": hashes_before, "code_changed_during_run": hashes_before != hashes_after,
        "cases": cases, "case_count": len(cases), "case_passed": sum(case["passed"] for case in cases),
        "input_group_registry": evaluation.input_groups,
        "comparison": comparison,
        "usage": {"requests": sum(value["model_calls"] for value in usage), "actual_cost": 0 if zero_cost else None,
                  "cost_unit": "SIMULATED", "zero_cost_verified": zero_cost, "external_requests": 0,
                  "unique_run_count": len(evaluation.runs)},
        "acceptance_passed": all(case["passed"] for case in cases) and comparison["passed"] and zero_cost and hashes_before == hashes_after,
        "limitations": ["24 个工程场景来自自建合成数据，未经教师审阅，不是 24 份专业教案或教学质量验证。",
                        "缺少真实 DeepSeek 调用、收费预算与专业标注；本工具不读取 .env、用户资料或远程服务。",
                        "不以单一综合分数汇总教学质量；运行、检查、教师、导出状态分别保留。",
                        "一组顺序模拟实验只验证调用结构；真实速度、质量和成本比较均证据不足。",
                        "本工具不覆盖浏览器交互、实际教学、部署运维或 Jev 真实协议验证；相关验证另行记录。"],
        "next_steps": ["非作者独立审查与复跑", "在明确供应商、资料范围、密钥和预算后执行真实模型验证", "取得专业样例与教师反馈后验证规则和试用适用性"],
    }
    if hashes_before != hashes_after:
        report["code_sha256_after"] = hashes_after
    write_json(output / "comparison.json", comparison)
    write_json(output / "report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="24-case offline ProductService engineering acceptance; no paid calls")
    parser.add_argument("--output", default="runtime/acceptance-v2")
    parser.add_argument("--db", help="Isolated SQLite database; defaults to OUTPUT/evaluation.sqlite3")
    args = parser.parse_args(argv)
    report = asyncio.run(run_evaluation(args.output, args.db,
        [sys.executable, "-m", "lesson_agent.product_evaluation", *(argv if argv is not None else sys.argv[1:])]))
    print(json.dumps({"report": str(Path(report["output_directory"]) / "report.json"),
        "cases_passed": report["case_passed"], "case_count": report["case_count"],
        "comparison_passed": report["comparison"]["passed"], "usage": report["usage"],
        "acceptance_passed": report["acceptance_passed"]}, ensure_ascii=False))
    return 0 if report["acceptance_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
