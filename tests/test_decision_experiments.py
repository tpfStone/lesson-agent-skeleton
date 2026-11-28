import copy

import pytest

from lesson_agent.decision_experiments import (
    ExperimentCase, ExperimentPlan, ReplayRecord, assigned_split, compare_replay,
    demo_replay, frozen_input_hash,
)
from lesson_agent.model_backends import D1_CRITERIA
from lesson_agent.product_contracts import DecisionRequestV2, DecisionResultV2, ModelUsage


def independent_case(case_id="case-a", group="group-a"):
    request = DecisionRequestV2(state={"restructure": True}, criteria=D1_CRITERIA, input_fingerprint="pending")
    request = request.model_copy(update={"input_fingerprint": frozen_input_hash(request)})
    return ExperimentCase(case_id=case_id, original_document_id=group, split=assigned_split(group), request=request,
        reference_label="design_change", label_source="verifiable_fact", label_evidence="Fixture explicitly sets restructure=true")


def record(case, backend, outcome, currency="USD", cost=0.1):
    return ReplayRecord(case_id=case.case_id, backend=backend, evidence_mode="captured_real", request_ids=(backend + case.case_id,),
        result=DecisionResultV2(decision_id="D1", question_version="2.0", input_fingerprint=case.request.input_fingerprint,
            outcome=outcome, actual_model="fixture-captured-model", latency_ms=10 if backend == "jev" else 20,
            usage=ModelUsage(input_tokens=10, output_tokens=5, actual_cost=cost, currency=currency, price_version="fixture")))


async def test_offline_demo_makes_no_quality_or_speed_claims():
    cases, records = await demo_replay()
    report = compare_replay(cases, records)
    assert report["recommendation"] == "evidence_insufficient"
    assert not report["jev_enabled"]
    assert report["label_sources"] == {"draft": 4}
    assert all(report["metrics"][split][backend]["independently_labeled_samples"] == 0
               for split in ("debug", "validation") for backend in ("rules", "generic", "jev"))
    assert "No complete captured-real" in " ".join(report["gaps"])


def test_generic_output_is_not_truth_and_currencies_stay_separate():
    cases = [independent_case("case-a"), independent_case("case-b")]
    records = [record(cases[0], "generic", "local_expression", "CNY"), record(cases[0], "jev", "design_change", "USD"),
               record(cases[1], "jev", "abstain", "EUR", 0.2)]
    report = compare_replay(cases, records)
    split = cases[0].split
    assert report["metrics"][split]["generic"]["wrong_routes"] == 1
    assert report["metrics"][split]["jev"]["wrong_routes"] == 0
    assert report["metrics"][split]["jev"]["misses_by_outcome"] == {"design_change": 1}
    assert report["metrics"][split]["jev"]["cost_by_currency"] == {"USD": 0.1, "EUR": 0.2}
    assert report["recommendation"] == "evidence_insufficient"


def test_group_leakage_and_input_mutation_are_rejected():
    case = independent_case()
    leaked = case.model_copy(update={"case_id": "another-version", "split": "debug" if case.split == "validation" else "validation"})
    with pytest.raises(ValueError, match="leaks"):
        compare_replay([case, leaked], [])
    case.request.state["restructure"] = False
    with pytest.raises(ValueError, match="fingerprint"):
        compare_replay([case], [])


def test_replay_binding_duplicate_and_unknown_cost():
    case = independent_case()
    row = record(case, "jev", "design_change")
    with pytest.raises(ValueError, match="duplicate"):
        compare_replay([case], [row, row])
    wrong = row.model_copy(update={"result": row.result.model_copy(update={"input_fingerprint": "different"})})
    with pytest.raises(ValueError, match="frozen"):
        compare_replay([case], [wrong])
    unknown = row.model_copy(update={"result": row.result.model_copy(update={"usage": ModelUsage()})})
    report = compare_replay([case], [unknown])
    assert report["metrics"][case.split]["jev"]["unknown_cost_requests"] == 1
    assert report["metrics"][case.split]["jev"]["cost_by_currency"] == {}


def test_label_source_cannot_be_a_model():
    case = independent_case()
    data = case.model_dump()
    data["label_source"] = "deepseek"
    with pytest.raises(ValueError):
        ExperimentCase.model_validate(data)


def test_actual_trace_requires_attempt_ids():
    case = independent_case()
    row = record(case, "jev", "design_change").model_copy(update={"attempts": 2})
    with pytest.raises(ValueError, match="attempt"):
        compare_replay([case], [row])


def test_failed_replay_with_stale_correct_outcome_cannot_recommend():
    group = next(f"validation-{i}" for i in range(100) if assigned_split(f"validation-{i}") == "validation")
    cases = [independent_case(f"case-{i}", group) for i in range(2)]
    records = []
    for case in cases:
        records.append(record(case, "generic", "design_change"))
        candidate = record(case, "jev", "design_change")
        candidate = candidate.model_copy(update={"result": candidate.result.model_copy(update={
            "execution_status": "failed", "fallback": "provider_unavailable"})})
        records.append(candidate)
    plan = ExperimentPlan(minimum_validation_samples=2, threshold_status="teacher_approved",
        hard_constraint_new_violations=0, e2e_status="captured")
    report = compare_replay(cases, records, plan)
    assert report["recommendation"] == "evidence_insufficient"
    assert report["metrics"]["validation"]["jev"]["abstentions"] == 2
    assert report["metrics"]["validation"]["jev"]["misses_by_outcome"] == {"design_change": 2}
    assert "Non-completed" in " ".join(report["gaps"])
    assert "fallback" in " ".join(report["gaps"])


@pytest.mark.parametrize("field,value", [("actual_model", ""), ("actual_model", "rules-2.0")])
def test_captured_model_identity_is_required(field, value):
    case = independent_case()
    row = record(case, "jev", "design_change")
    row = row.model_copy(update={"result": row.result.model_copy(update={field: value})})
    with pytest.raises(ValueError, match="actual model"):
        compare_replay([case], [row])


def test_captured_request_ids_cannot_be_empty_or_reused():
    cases = [independent_case(f"c{i}") for i in range(2)]
    records = [record(case, "jev", "design_change").model_copy(update={"request_ids": ("same-request",)}) for case in cases]
    with pytest.raises(ValueError, match="reused"):
        compare_replay(cases, records)
    with pytest.raises(ValueError, match="Empty"):
        compare_replay(cases, [records[0].model_copy(update={"request_ids": ("",)})])


def test_unknown_tokens_price_version_and_distribution_are_evidence_gaps():
    group = next(f"g{i}" for i in range(100) if assigned_split(f"g{i}") == "validation")
    cases = [independent_case(f"c{i}", group) for i in range(2)]
    records = [record(case, backend, "design_change") for case in cases for backend in ("generic", "jev")]
    records = [row.model_copy(update={"result": row.result.model_copy(update={"usage": ModelUsage(actual_cost=0.01, currency="USD")})}) for row in records]
    plan = ExperimentPlan(minimum_validation_samples=2, threshold_status="teacher_approved", hard_constraint_new_violations=0, e2e_status="captured")
    report = compare_replay(cases, records, plan)
    assert report["recommendation"] == "evidence_insufficient"
    assert "token usage" in " ".join(report["gaps"])
    assert "probability distributions" in " ".join(report["gaps"])
    invalid = records[0].model_copy(update={"result": records[0].result.model_copy(update={"usage": ModelUsage(actual_cost=0.01, currency="")})})
    with pytest.raises(ValueError, match="currency"):
        compare_replay(cases, [invalid])


def test_zero_latency_is_missing_measurement_not_a_speedup():
    group = next(f"g{i}" for i in range(100) if assigned_split(f"g{i}") == "validation")
    cases = [independent_case(f"c{i}", group) for i in range(2)]
    records = [record(case, backend, "design_change") for case in cases for backend in ("generic", "jev")]
    records = [row.model_copy(update={"result": row.result.model_copy(update={"latency_ms": 0,
        "probabilities": {key: float(key == "design_change") for key in D1_CRITERIA}})}) for row in records]
    report = compare_replay(cases, records, ExperimentPlan(minimum_validation_samples=2,
        threshold_status="teacher_approved", hard_constraint_new_violations=0, e2e_status="captured"))
    assert report["recommendation"] == "evidence_insufficient"
    assert "unmeasured" in " ".join(report["gaps"])


def test_shared_completed_prefix_cannot_replace_frozen_validation_set():
    group = next(f"g{i}" for i in range(100) if assigned_split(f"g{i}") == "validation")
    cases = [independent_case(f"c{i}", group) for i in range(4)]
    records = [record(case, backend, "design_change") for case in cases for backend in ("generic", "jev")]
    records = [row.model_copy(update={"result": row.result.model_copy(update={
        "probabilities": {key: float(key == "design_change") for key in D1_CRITERIA}})}) for row in records]
    plan = ExperimentPlan(minimum_validation_samples=2, threshold_status="teacher_approved",
        hard_constraint_new_violations=0, e2e_status="captured")
    complete = compare_replay(cases, records, plan)
    assert complete["recommendation"] == "candidate_for_independent_review"
    partial = compare_replay(cases, records[:4], plan)
    assert partial["recommendation"] == "evidence_insufficient"
    assert "Frozen validation set is incomplete" in " ".join(partial["gaps"])
    assert partial["validation_coverage"]["missing_by_backend"] == {"generic": ["c2", "c3"], "jev": ["c2", "c3"]}
