import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from lesson_agent.contracts import *
from lesson_agent.exporting import Exporter
from lesson_agent.providers import MockProvider, ProviderRegistry
from lesson_agent.service import LessonService


async def test_normal_revision_and_honest_missing_coverage(completed):
    service, result = completed
    first, final = service.store.versions(result["run_id"])
    assert first.document.activities[-1].feedback_action == ""
    assert final.document.activities[-1].feedback_action
    assert final.parent_version_id == first.version_id
    assert first.document.activities[:2] == final.document.activities[:2]
    assert first.document.goals == final.document.goals
    assert final.content_hash != first.content_hash
    delivery = service.store.delivery(result["run_id"])
    assert delivery.check_status == "incomplete"
    assert set(delivery.aggregation.missing_criteria) == {
        "SOURCE-01@0.1",
        "REQUEST-01@0.1",
    }
    assert len(delivery.aggregation.accepted_work_ids) == 2
    assert all(f.conclusion != "unsatisfied" for f in delivery.aggregation.findings)
    assert any(f.conclusion == "undetermined" for f in delivery.aggregation.findings)
    assert delivery.changes[0].block_id == "A3"
    assert delivery.changes[0].changed_fields == ("feedback_action",)
    assert (
        delivery.teacher_status == "not_reviewed" and delivery.model_mode == "simulated"
    )
    assert final.document.sources == ()
    assert all(
        c.human_validation_status == "draft_pending_teacher_validation"
        for c in delivery.configuration.criteria
    )
    assert result["usage"]["model_calls"] == 9
    # Fresh connection and service can read exact old snapshots and both versions.
    reopened = LessonService(service.store.path, service.exporter.root)
    assert reopened.store.read_version(first.version_id) == first
    assert reopened.store.delivery(result["run_id"]) == delivery
    with service.store.connect() as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(
                "UPDATE versions SET payload='{}' WHERE version_id=?",
                (first.version_id,),
            )


async def test_real_json_markdown_export_content(completed):
    service, result = completed
    delivery = service.store.delivery(result["run_id"])
    exports = {e["format"]: e for e in result["exports"]}
    loaded = DeliverySnapshot.model_validate_json(
        Path(exports["json"]["path"]).read_text(encoding="utf-8")
    )
    assert loaded == delivery
    text = Path(exports["md"]["path"]).read_text(encoding="utf-8")
    for expected in (
        delivery.version.version_id,
        delivery.version.content_hash,
        "模拟",
        "待教师验证",
        "A3",
        "45 分钟",
        "## 学习目标",
        "反馈后行动",
    ):
        assert expected in text
    assert "????" not in text
    assert exports["md"]["status"] == "succeeded"


async def test_export_failure_is_independent_and_retry_does_not_regenerate(
    completed, monkeypatch
):
    service, result = completed
    original = service.exporter.render

    def broken(snapshot, format):
        if format == "md":
            raise OSError("simulated renderer failure")
        return original(snapshot, format)

    monkeypatch.setattr(service.exporter, "render", broken)
    exports = {e["format"]: e for e in service.exporter.export(result["run_id"])}
    assert exports["json"]["status"] == "succeeded"
    assert exports["md"]["status"] == "failed" and exports["md"]["path"] is None
    monkeypatch.setattr(service.exporter, "render", original)
    service.exporter.export(result["run_id"], ("md",))
    assert all(
        e["status"] == "succeeded" for e in service.store.exports(result["run_id"])
    )
    assert (
        service.store.usage(result["run_id"])["model_calls"]
        == result["usage"]["model_calls"]
    )


@pytest.mark.parametrize(
    "data",
    [
        {"subject": " "},
        {"grade": ""},
        {"topic": "x" * 201},
        {"duration_minutes": 0},
        {"duration_minutes": 181},
        {"duration_minutes": "45"},
        {"unknown_field": "ignored?"},
    ],
)
def test_invalid_input_rejected_before_model(task, data):
    with pytest.raises(ValidationError):
        TaskInput.model_validate(task.model_dump() | data)


async def test_idempotency_and_conflicting_requests(service, task):
    result = await service.generate(task, idempotency_key="once")
    repeat = await service.generate(task, idempotency_key="once")
    assert repeat["run_id"] == result["run_id"]
    assert repeat["usage"]["model_calls"] == 9
    with pytest.raises(ValueError, match="幂等键"):
        service.create(
            task.model_copy(update={"topic": "another"}), idempotency_key="once"
        )


async def test_blueprint_repaired_before_content(tmp_path, task):
    providers = ProviderRegistry()
    providers.register("bad-blueprint", MockProvider(bad_blueprint=True))
    service = LessonService(tmp_path / "db", tmp_path / "out", providers=providers)
    result = await service.generate(task, Configuration(provider="bad-blueprint"))
    attempts = service.store.attempts(result["run_id"])
    checks = [
        a["payload"]["payload"]["status"]
        for a in attempts
        if a["payload"]["binding"]["node_id"] == "N33"
    ]
    assert checks == ["revise", "ready"]
    order = [a["payload"]["binding"]["node_id"] for a in attempts]
    assert order.index("N40") > max(i for i, n in enumerate(order) if n == "N33")
    assert result["run_status"] == "completed"


async def test_blueprint_bound_stops_without_content(tmp_path, task):
    providers = ProviderRegistry()
    providers.register("bad-blueprint", MockProvider(bad_blueprint=True))
    service = LessonService(tmp_path / "db", tmp_path / "out", providers=providers)
    result = await service.generate(
        task, Configuration(provider="bad-blueprint", limits=Limits(blueprint_rounds=0))
    )
    assert result["run_status"] == "stopped"
    assert result["stop_reason"] == "blueprint_revision_limit"
    assert result["versions"] == []


async def test_finite_revision_and_no_unlimited_retry(tmp_path, task):
    providers = ProviderRegistry()
    providers.register("stubborn", MockProvider(always_bad=True))
    service = LessonService(tmp_path / "db", tmp_path / "out", providers=providers)
    result = await service.generate(task, Configuration(provider="stubborn"))
    assert result["run_status"] == "stopped"
    assert result["stop_reason"] == "revision_limit"
    assert len(result["versions"]) == 2
    assert result["usage"]["model_calls"] == 9
    assert service.store.delivery(result["run_id"]).check_status != "checks_satisfied"


async def test_stagnation_stops_before_larger_revision_limit(tmp_path, task):
    providers = ProviderRegistry()
    providers.register("stubborn", MockProvider(always_bad=True))
    service = LessonService(tmp_path / "db", tmp_path / "out", providers=providers)
    result = await service.generate(
        task, Configuration(provider="stubborn", limits=Limits(revision_rounds=3))
    )
    assert result["stop_reason"] == "revision_stagnation"
    assert len(result["versions"]) == 2


async def test_cancel_before_dispatch(service, task):
    run_id = service.create(task)
    assert service.store.cancel(run_id)
    await service.execute(run_id)
    assert service.summary(run_id)["run_status"] == "cancelled"
    assert service.store.usage(run_id)["model_calls"] == 0


async def test_cancel_inflight_keeps_candidate_and_stops_new_calls(tmp_path, task):
    class SlowReview(MockProvider):
        async def review(self, request):
            await asyncio.sleep(0.5)
            return await super().review(request)

    providers = ProviderRegistry()
    providers.register("slow", SlowReview())
    service = LessonService(tmp_path / "db", tmp_path / "out", providers=providers)
    run_id = service.create(task, Configuration(provider="slow"))
    running = asyncio.create_task(service.execute(run_id))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if service.store.usage(run_id)["model_calls"] >= 6:
            break
    assert service.store.versions(run_id)
    service.store.cancel(run_id)
    calls = service.store.usage(run_id)["model_calls"]
    await running
    await asyncio.sleep(0.03)
    assert service.summary(run_id)["run_status"] == "cancelled"
    assert service.store.usage(run_id)["model_calls"] == calls
    assert service.store.usage(run_id)["unknown_cost_calls"] >= 1
    assert service.store.delivery(run_id).check_status == "incomplete"


async def test_budget_stop_preserves_candidate(service, task):
    result = await service.generate(
        task, Configuration(limits=Limits(max_model_calls=4))
    )
    assert result["usage"]["model_calls"] == 4
    assert result["run_status"] == "stopped"
    assert result["check_status"] == "incomplete"
    assert len(result["versions"]) == 1
    # Budget failures in required reviews remain explicit missing coverage.
    assert all(
        "R2" not in w and "R4" not in w
        for w in service.store.delivery(result["run_id"]).aggregation.accepted_work_ids
    )


async def test_deadline_stops(service, task):
    result = await service.generate(
        task, Configuration(limits=Limits(task_timeout_seconds=0.0001))
    )
    assert result["run_status"] == "stopped"
    assert result["stop_reason"] == "task_deadline"
    assert result["usage"]["model_calls"] == 0


@pytest.mark.parametrize("mode", ["disabled", "mock-unknown", "mock-timeout"])
async def test_decision_fallback_never_removes_required_work(service, task, mode):
    result = await service.generate(task, Configuration(decision_provider=mode))
    sets = [
        s
        for s in service.store.work_sets(result["run_id"])
        if ":reviews-" in s.work_set_id
    ]
    assert all(
        {i.binding.node_id for i in s.items} == {"R1", "R2", "R3", "R4"} for s in sets
    )
    assert result["check_status"] == "incomplete"
    if mode == "mock-timeout":
        assert result["usage"]["unknown_cost_calls"] == 1


def test_unconfigured_real_provider_is_explicit(service, task):
    with pytest.raises(ValueError, match="真实模型未配置"):
        service.create(task, Configuration(provider="real"))
