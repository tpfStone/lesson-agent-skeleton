import asyncio
from dataclasses import replace
from decimal import Decimal
import json
import threading

import httpx
import pytest

from lesson_agent.decision_experiments import ExperimentCase, ExperimentPlan, assigned_split, compare_replay, frozen_input_hash, ReplayRecord
from lesson_agent.live_experiments import CollectionBlocked, LiveExperimentCollector, main, write_collection
from lesson_agent.model_backends import D1_CRITERIA, DeepSeekProvider, GenericDecisionProvider, JevDecisionProvider, PriceSchedule, ProviderSettings
from lesson_agent.product_contracts import DecisionRequestV2, Conditions, ModelRequest, ProductConfig, Route, TaskSpec
from lesson_agent.product_store import ProductStore


def cases(count=1):
    result = []
    for index in range(count):
        request = DecisionRequestV2(state={"allowed_paths": ["/blocks/0/text"], "explicit_edit_kind": "expression"},
            criteria=D1_CRITERIA, input_fingerprint="pending")
        request = request.model_copy(update={"input_fingerprint": frozen_input_hash(request)})
        group = "source-" + str(index)
        result.append(ExperimentCase(case_id="case-" + str(index), original_document_id=group,
            split=assigned_split(group), request=request, label_source="draft", reference_label="local_expression"))
    return result


def answer(outcome="design_change", *, valid=True):
    return {"type": "choice", "choice": outcome, "probabilities": {key: float(key == outcome) * (1 if valid else 0.5) for key in D1_CRITERIA}, "confidence": 0.9}


def payload(request, *, valid=True, known=True):
    if request.url.host == "api.deepseek.com":
        body = {"model": "deepseek-test-wire", "choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(answer(valid=valid) | {"decision_id": "D1"})}}]}
        if known:
            body["usage"] = {"prompt_tokens": 10, "completion_tokens": 5}
    else:
        body = {"model": "jev-test-wire", "answers": {"D1": answer(valid=valid)}}
        if known:
            body["usage"] = {"inputTokens": 10, "outputTokens": 5}
    return body


@pytest.fixture
def settings():
    return ProviderSettings(deepseek_api_key="synthetic-key", ai_gateway_api_key="synthetic-gateway-key",
        allow_paid_tests=True, allowed_providers=("deepseek", "vercel-ai-gateway"), data_scope="synthetic-cases",
        budget_amount=Decimal("1"), budget_currency="USD", jev_mode="shadow")


@pytest.fixture
def price():
    return PriceSchedule(currency="USD", version="synthetic-v1", input_per_million=Decimal("1"), output_per_million=Decimal("1"))


def collector(tmp_path, settings, price, handler, *, cap=1, max_calls=100, active_timeout=600):
    store = ProductStore(tmp_path / "shared.sqlite3")
    transport = httpx.MockTransport(handler)
    generic = GenericDecisionProvider(DeepSeekProvider(settings, pricing=price, transport=transport))
    jev = JevDecisionProvider(settings, pricing=price, transport=transport)
    return LiveExperimentCollector(store, generic, jev, scope="synthetic-cases", project_budgets={"USD": cap},
        experiment_budgets={"USD": cap}, max_calls=max_calls, active_timeout=active_timeout)


async def test_default_dry_run_does_not_require_config_or_send(tmp_path, price):
    calls = []
    agent = collector(tmp_path, ProviderSettings(), price, lambda req: calls.append(req))
    result = await agent.collect(cases())
    assert not calls
    assert result["ledger"]["model_calls"] == 0
    assert result["reason"] == "dry_run_no_network"
    assert [r["backend"] for r in result["records"]] == ["rules"]
    assert not agent.store.list_tasks("isolated-experiments")


@pytest.mark.parametrize("fault", ["stopped", "unknown_ledger"])
async def test_collection_output_rejects_positive_replay_when_execution_or_ledger_incomplete(tmp_path, settings, price, fault):
    sent = []
    def handler(req):
        sent.append(req)
        return httpx.Response(200, json=payload(req))
    agent = collector(tmp_path, settings, price, handler)
    group = next(f"validation-{i}" for i in range(100) if assigned_split(f"validation-{i}") == "validation")
    frozen = [case.model_copy(update={"original_document_id": group, "split": "validation",
        "reference_label": "design_change", "label_source": "independent_human",
        "label_evidence": "Synthetic test fixture for report gates, not a real teacher review"}) for case in cases(2)]
    plan = ExperimentPlan(minimum_validation_samples=2, threshold_status="teacher_approved",
        hard_constraint_new_violations=0, e2e_status="captured")
    collected = await agent.collect(frozen, plan, execute_paid=True)
    records = [ReplayRecord.model_validate(row) for row in collected["records"]]
    # Constructed replay data exercises the wrapper gate; MockTransport itself
    # remains marked simulated by the collector, with no real model request.
    records = [row if row.backend == "rules" else row.model_copy(update={
        "evidence_mode": "captured_real", "attempt_latencies_ms": (10 if row.backend == "jev" else 20,)}) for row in records]
    assert compare_replay(frozen, records, plan)["recommendation"] == "candidate_for_independent_review"
    with agent.store.connect() as db:
        if fault == "stopped":
            db.execute("UPDATE p_runs SET status='stopped' WHERE run_id=?", (collected["run_id"],))
        else:
            db.execute("UPDATE p_calls SET state='unknown',actual=NULL WHERE run_id=?", (collected["run_id"],))
    report = agent._output(frozen, plan, records, collected["run_id"], "fault_injection")
    assert report["replay"]["recommendation"] == "evidence_insufficient"
    assert any(("not completed" if fault == "stopped" else "Shared ledger") in gap for gap in report["replay"]["gaps"])
    assert len(sent) == 4


@pytest.mark.parametrize("changes", [{"allow_paid_tests": False}, {"deepseek_api_key": ""}, {"ai_gateway_api_key": ""},
    {"budget_amount": Decimal(0)}, {"allowed_providers": ("deepseek",)}, {"data_scope": "other"},
    {"budget_currency": "CNY"}, {"jev_mode": "off"}, {"jev_mode": "enabled"}])
async def test_missing_authorization_is_zero_network(tmp_path, settings, price, changes):
    calls = []
    agent = collector(tmp_path, replace(settings, **changes), price, lambda req: calls.append(req))
    with pytest.raises(CollectionBlocked):
        await agent.collect(cases(), execute_paid=True)
    assert not calls


async def test_shared_ledger_permits_mapping_shadow_and_rerun(tmp_path, settings, price):
    sent = []
    def handler(request):
        sent.append(request)
        with agent.store.connect() as db:
            assert db.execute("SELECT count(*) FROM p_calls WHERE state='sent'").fetchone()[0] == 1
        return httpx.Response(200, json=payload(request))
    agent = collector(tmp_path, settings, price, handler)
    result = await agent.collect(cases(2), execute_paid=True, experiment_id="paired")
    assert result["reason"] == "collection_complete"
    assert len(sent) == 4
    assert result["ledger"]["model_calls"] == 4
    assert settings.deepseek_api_key not in json.dumps(result)
    assert settings.ai_gateway_api_key not in json.dumps(result)
    assert len(result["records"]) == 6
    assert all(r["evidence_mode"] == "simulated" for r in result["records"])
    jev = [r for r in result["records"] if r["backend"] == "jev"]
    assert all(r["result"]["outcome"] == "design_change" and r["result"]["actual_model"] == "jev-test-wire" for r in jev)
    assert next(r for r in result["records"] if r["backend"] == "rules")["result"]["outcome"] == "local_expression"
    first, second = result["request_mapping"][:2]
    assert first["provider_request_id"] == second["provider_request_id"]
    assert first["ledger_request_id"] != second["ledger_request_id"]
    assert len({r["ledger_request_id"] for r in result["request_mapping"]}) == 4
    replay = await agent.collect(cases(2), execute_paid=True, experiment_id="paired")
    assert replay["reason"] == "existing_collection_no_resend"
    assert len(sent) == 4
    assert replay["records"] == result["records"]
    changed = cases(2)
    changed[0] = changed[0].model_copy(update={"label_evidence": "changed frozen metadata"})
    with pytest.raises(ValueError, match="幂等"):
        await agent.collect(changed, execute_paid=True, experiment_id="paired")
    assert len(sent) == 4


async def test_unknown_usage_retains_reservation_blocks_other_backend_and_run(tmp_path, settings, price):
    sent = []
    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=payload(request, known=False))
    agent = collector(tmp_path, settings, price, handler)
    result = await agent.collect(cases(), execute_paid=True)
    assert len(sent) == 1
    assert result["reason"] == "unknown_usage_requires_reconciliation"
    assert result["ledger"]["by_currency"]["USD"]["retained_reservations"] > 0
    assert result["ledger"]["by_currency"]["USD"]["unknown_calls"] == 1
    assert len(result["records"]) == 2
    second = await agent.collect(cases(), execute_paid=True, experiment_id="new-explicit-run")
    assert second["reason"] == "unknown_usage_requires_reconciliation"
    assert second["ledger"]["model_calls"] == 0
    assert len(sent) == 1


async def test_known_invalid_result_retries_once_and_sums_all_attempts(tmp_path, settings, price):
    sent = []
    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=payload(request, valid=len(sent) != 1))
    agent = collector(tmp_path, settings, price, handler)
    result = await agent.collect(cases(), execute_paid=True)
    assert len(sent) == 3
    generic = next(r for r in result["records"] if r["backend"] == "generic")
    assert generic["attempts"] == 2
    assert len(generic["attempt_usages"]) == 2
    assert len(generic["attempt_latencies_ms"]) == 2
    assert result["request_mapping"][1]["provider_request_id"].endswith("-attempt-2")
    assert result["ledger"]["by_currency"]["USD"]["known_cost"] == pytest.approx(0.000045)


async def test_repeated_known_failure_stops_at_two_attempts(tmp_path, settings, price):
    sent = []
    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=payload(request, valid=False))
    agent = collector(tmp_path, settings, price, handler)
    result = await agent.collect(cases(), execute_paid=True)
    assert len(sent) == 4
    assert all(r["attempts"] == 2 for r in result["records"] if r["backend"] != "rules")
    assert result["replay"]["recommendation"] == "evidence_insufficient"


async def test_call_limit_preserves_partial_attempt_evidence(tmp_path, settings, price):
    sent = []
    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=payload(request, valid=False))
    agent = collector(tmp_path, settings, price, handler, max_calls=1)
    result = await agent.collect(cases(), execute_paid=True)
    assert len(sent) == 1
    assert result["reason"] == "model_call_limit"
    failed = next(r for r in result["records"] if r["backend"] == "generic")
    assert failed["attempts"] == 1
    assert failed["result"]["execution_status"] == "failed"


async def test_project_budget_is_shared_with_previous_experiment(tmp_path, settings, price):
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(200, json=payload(req))
    # Less than either conservative reservation: cannot send any initial call.
    agent = collector(tmp_path, settings, price, handler, cap=0.000001)
    result = await agent.collect(cases(), execute_paid=True)
    assert result["reason"] == "task_or_project_budget"
    assert not calls


async def test_concurrent_experiments_share_atomic_project_reservation(tmp_path, settings, price):
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []
    async def handler(req):
        sent.append(req)
        entered.set()
        await release.wait()
        return httpx.Response(200, json=payload(req))
    agent = collector(tmp_path, settings, price, handler)
    # Enough for one in-flight conservative DeepSeek reservation, not two.
    cap = agent.generic.estimate(cases()[0].request)[0] * 1.2
    agent.project_budgets = {"USD": cap}
    agent.experiment_budgets = {"USD": cap}
    first = asyncio.create_task(agent.collect(cases(), execute_paid=True, experiment_id="first"))
    await asyncio.wait_for(entered.wait(), 2)
    second = await agent.collect(cases(), execute_paid=True, experiment_id="second")
    assert second["reason"] == "task_or_project_budget"
    assert len(sent) == 1
    release.set()
    await first


async def test_multiple_currencies_are_separate_and_unknown_blocks_all(tmp_path, settings, price):
    sent = []
    def handler(req):
        sent.append(req)
        return httpx.Response(200, json=payload(req))
    agent = collector(tmp_path, settings, price, handler)
    second_settings = replace(settings, budget_currency="CNY")
    cny_price = PriceSchedule(currency="CNY", version="synthetic-cny", input_per_million=1, output_per_million=1)
    agent.jev = JevDecisionProvider(second_settings, pricing=cny_price, transport=httpx.MockTransport(handler))
    agent.project_budgets = agent.experiment_budgets = {"USD": 1, "CNY": 1}
    result = await agent.collect(cases(), execute_paid=True)
    assert set(result["ledger"]["by_currency"]) == {"USD", "CNY"}
    assert len(sent) == 2
    with agent.store.connect() as db:
        db.execute("UPDATE p_calls SET state='unknown',actual=NULL WHERE currency='CNY'")
    blocked = await agent.collect(cases(), execute_paid=True, experiment_id="must-not-send-usd")
    assert blocked["reason"] == "unknown_usage_requires_reconciliation"
    assert len(sent) == 2


async def test_cross_currency_unknown_is_checked_inside_reservation_transaction(tmp_path, settings, price, monkeypatch):
    sent = []
    def handler(req):
        sent.append(req)
        return httpx.Response(200, json=payload(req))
    agent = collector(tmp_path, settings, price, handler)
    agent.jev = JevDecisionProvider(replace(settings, budget_currency="CNY"),
        pricing=PriceSchedule(currency="CNY", version="synthetic-cny", input_per_million=1, output_per_million=1),
        transport=httpx.MockTransport(handler))
    agent.project_budgets = agent.experiment_budgets = {"USD": 1, "CNY": 1}
    background = agent.store.create("background-owner", TaskSpec(conditions=Conditions(subject="test", grade="5", topic="race")),
        ProductConfig(budgets={"USD": 1}), Route(path="standard", reason_codes=("test",), input_fingerprint="background"), "background")
    lease = agent.store.acquire(background)
    request = ModelRequest(request_id="background-pending", operation="decision", input={}, output_schema={},
        instructions="synthetic pending request", profile_id="generic-trial", profile_version="2.0", prompt_version="2.0")
    agent.store.reserve(background, lease, request, "deepseek", "background", 1, 0.001, "USD", "synthetic", {"USD": 1})
    reserve = agent.store.reserve
    changed = []
    def concurrent_reserve(*args, **kwargs):
        assert kwargs["global_unknown_guard"] is True
        if args[7] == "CNY":
            # Another connection settles USD after the collector's advisory
            # unknown query but before its CNY reservation transaction.
            thread = threading.Thread(target=lambda: agent.store.settle("background-pending", None, error="response_lost"))
            thread.start(); thread.join(timeout=2)
            assert not thread.is_alive()
            changed.append(True)
        return reserve(*args, **kwargs)
    monkeypatch.setattr(agent.store, "reserve", concurrent_reserve)
    result = await agent.collect(cases(), execute_paid=True)
    assert changed == [True]
    assert len(sent) == 1
    assert result["reason"] == "unknown_usage_requires_reconciliation"
    assert all(row["provider"] == "deepseek" for row in agent.store.calls(result["run_id"]))


async def test_cancelled_lease_cannot_schedule_next_provider(tmp_path, settings, price):
    sent = []
    def handler(req):
        sent.append(req)
        run = agent.store.list_tasks("isolated-experiments")[0]
        agent.store.cancel(run["run_id"], "isolated-experiments")
        return httpx.Response(200, json=payload(req))
    agent = collector(tmp_path, settings, price, handler)
    result = await agent.collect(cases(), execute_paid=True)
    assert len(sent) == 1
    assert result["execution_status"] == "cancelled"
    assert result["ledger"]["by_currency"]["USD"]["known_cost"] > 0
    # Evidence is recovered from the persisted attempt event after lease fencing.
    assert any(r["backend"] == "generic" for r in result["records"])


async def test_timeout_persists_unknown_latency_and_stops(tmp_path, settings, price):
    async def handler(request):
        await asyncio.sleep(0.03)
        raise httpx.ReadTimeout("synthetic", request=request)
    agent = collector(tmp_path, settings, price, handler)
    result = await agent.collect(cases(), execute_paid=True)
    row = next(r for r in result["records"] if r["backend"] == "generic")
    assert row["result"]["latency_ms"] >= 20
    assert row["result"]["execution_status"] == "timeout"
    assert result["ledger"]["by_currency"]["USD"]["unknown_calls"] == 1


async def test_run_timeout_retains_cancelled_attempt_evidence(tmp_path, settings, price):
    async def handler(request):
        await asyncio.sleep(0.3)
        return httpx.Response(200, json=payload(request))
    agent = collector(tmp_path, settings, price, handler, active_timeout=0.04)
    result = await agent.collect(cases(), execute_paid=True)
    assert result["reason"] == "experiment_active_timeout"
    row = next(r for r in result["records"] if r["backend"] == "generic")
    assert row["result"]["usage"]["actual_cost"] is None
    assert row["result"]["latency_ms"] > 0


def test_cli_defaults_ignore_env_file_and_paid_requires_explicit_files(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Dry run must not load an environment file")
    monkeypatch.setattr("lesson_agent.live_experiments.load_env", forbidden)
    out = tmp_path / "collection.json"
    assert main(["--env-file", "missing.env", "--db", str(tmp_path / "db.sqlite3"), "--output", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["ledger"]["model_calls"] == 0
    assert out.with_name("collection.records.json").is_file()
    with pytest.raises(SystemExit):
        main(["--execute-paid"])
