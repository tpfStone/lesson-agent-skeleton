"""Actual ProductService executions; these checks do not judge pedagogy."""
import asyncio
import json
import pytest

from lesson_agent.product_evaluation import CASE_DEFINITIONS, Evaluation, run_evaluation


@pytest.fixture(scope="module")
def acceptance(tmp_path_factory):
    output = tmp_path_factory.mktemp("evaluation")
    report = asyncio.run(run_evaluation(output, output / "separate.sqlite3"))
    return output, report


def test_actual_24_case_acceptance_persists_inputs_assertions_and_usage(acceptance):
    output, report = acceptance
    assert report["acceptance_passed"], [(c["case_id"], c["error"]) for c in report["cases"] if not c["passed"]]
    assert report["case_count"] == report["case_passed"] == 24
    assert len({c["case_id"] for c in CASE_DEFINITIONS}) == 24
    assert all(c["source"] == "synthetic" and c["teacher_review"] == "draft" and c["original_document_id"] for c in report["cases"])
    assert all(c["assertions"] and all(a["passed"] for a in c["assertions"]) for c in report["cases"])
    assert report["usage"]["requests"] > 0
    assert report["usage"]["actual_cost"] == report["usage"]["external_requests"] == 0
    assert report["usage"]["zero_cost_verified"]
    assert json.loads((output / "report.json").read_text(encoding="utf-8")) == report
    assert len(json.loads((output / "case-definitions.json").read_text(encoding="utf-8"))) == 24
    for case in report["cases"]:
        saved = json.loads((output / "cases" / (case["case_id"] + ".json")).read_text(encoding="utf-8"))
        assert saved == case
        for artifact in case["run_artifacts"]:
            run = json.loads((output / artifact).read_text(encoding="utf-8"))
            assert run["run_id"] in case["run_ids"]
            assert run["task"]["conditions"]["topic"]
            assert run["config"]["provider"] in {"mock-a", "mock-b"}
            assert run["teacher_status"] == "not_reviewed"
            assert run["check_status"] != "checks_satisfied"
    assert "lesson_agent/product_service.py" in report["code_sha256"]
    assert not any(".env" in path for path in report["code_sha256"])
    base_input = next(value for value in report["input_group_registry"].values() if "E01" in value["case_ids"])
    assert set(base_input["case_ids"]) == {"E01", "E04", "E20", "E21", "E22", "E24"}


def test_paired_variants_have_equal_limits_full_reviews_and_truthful_timings(acceptance):
    _, report = acceptance
    comparison = report["comparison"]
    assert comparison["passed"], comparison["error"]
    standard, single = comparison["results"]
    assert [standard["model_calls"], single["model_calls"]] == [4, 3]
    assert standard["task_hash"] == single["task_hash"]
    assert standard["review_rule_ids"] == single["review_rule_ids"]
    assert len(standard["review_rule_ids"]) == 14
    assert standard["rules_hash"] == single["rules_hash"]
    assert standard["profile_hash"] == single["profile_hash"]
    assert standard["config"]["max_calls"] == single["config"]["max_calls"] == 12
    for result in (standard, single):
        times = result["timing_ms_from_execution_start"]
        assert 0 < times["first_draft_persisted_ms"] <= times["required_reviews_persisted_ms"] <= times["all_files_persisted_ms"]
        assert result["check_status"] == "incomplete" and result["unresolved"]
        assert result["operations"]["review"] == 2
    assert comparison["real_speed_evidence"] == comparison["real_quality_evidence"] == "insufficient"
    assert comparison["default_enabled"] is False


async def test_scenario_exception_is_saved_as_failure_not_engineering_pass(tmp_path, monkeypatch):
    evaluation = Evaluation(tmp_path, tmp_path / "fail.sqlite3")

    async def fail(_):
        raise RuntimeError("synthetic_failure_before_assertions")

    monkeypatch.setattr(evaluation, "scenario", fail)
    case = await evaluation.run_case(CASE_DEFINITIONS[0])
    assert case["passed"] is False
    assert case["error"]["message"] == "synthetic_failure_before_assertions"
    assert case["assertions"] == []
    assert json.loads((tmp_path / "cases/E01.json").read_text(encoding="utf-8"))["passed"] is False


def test_same_original_document_variants_share_group_to_avoid_data_leakage():
    cases = {c["case_id"]: c for c in CASE_DEFINITIONS}
    base_group = cases["E01"]["original_document_id"]
    assert all(cases[f"E{i:02}"]["original_document_id"] == base_group for i in range(7, 18))
    assert cases["E23"]["original_document_id"] == base_group
    assert all(cases[key]["original_document_id"] == base_group for key in ("E04", "E20", "E21", "E22", "E24"))
    assert len({c["original_document_id"] for c in CASE_DEFINITIONS}) < len(CASE_DEFINITIONS)


async def test_identical_frozen_input_in_another_group_fails_before_creating_or_sending(tmp_path):
    evaluation = Evaluation(tmp_path, tmp_path / "groups.sqlite3")
    first = await evaluation.run_case(CASE_DEFINITIONS[0])
    assert first["passed"]
    runs_before = len(evaluation.runs)
    calls_before = sum(len(provider.requests) for provider in evaluation.providers.values())
    wrong_group = {**CASE_DEFINITIONS[3], "original_document_id": "incorrect-independent-document"}
    result = await evaluation.run_case(wrong_group)
    assert result["passed"] is False
    assert result["error"]["message"] == "identical_frozen_input_stays_in_one_original_group"
    assert not result["run_ids"]
    assert len(evaluation.runs) == runs_before
    assert sum(len(provider.requests) for provider in evaluation.providers.values()) == calls_before
