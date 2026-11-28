"""Reproducible offline decision comparison. This CLI cannot make paid requests."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from .contracts import Model, digest
from .model_backends import D1_CRITERIA, RuleDecisionProvider
from .product_contracts import DecisionRequestV2, DecisionResultV2, ModelUsage


def frozen_input_hash(request: DecisionRequestV2) -> str:
    """Business identity excluded; every backend gets the exact same semantic data."""
    return digest({"decision_id": request.decision_id, "question_version": request.question_version,
                   "state": request.state, "criteria": request.criteria})


class ExperimentCase(Model):
    case_id: str
    original_document_id: str
    split: Literal["debug", "validation"]
    request: DecisionRequestV2
    reference_label: str | None = None
    label_source: Literal["verifiable_fact", "independent_human", "teacher_review", "draft", "unlabeled"] = "unlabeled"
    label_evidence: str = ""

    @model_validator(mode="after")
    def frozen_and_labeled(self):
        if self.request.input_fingerprint != frozen_input_hash(self.request):
            raise ValueError("Case fingerprint does not match frozen state/question/criteria")
        if self.reference_label is not None and self.reference_label not in self.request.criteria:
            raise ValueError("Reference label is outside allowed outcomes")
        if self.label_source in {"verifiable_fact", "independent_human", "teacher_review"} and (not self.label_evidence.strip() or self.reference_label is None):
            raise ValueError("Independent labels require evidence and a label")
        if self.label_source == "unlabeled" and self.reference_label is not None:
            raise ValueError("Unlabeled case cannot have a reference label")
        return self


class ReplayRecord(Model):
    case_id: str
    backend: Literal["rules", "generic", "jev"]
    evidence_mode: Literal["simulated", "captured_real"]
    result: DecisionResultV2
    attempts: int = Field(default=1, ge=1, le=2)
    request_ids: tuple[str, ...] = ()
    attempt_usages: tuple[ModelUsage, ...] = ()
    attempt_latencies_ms: tuple[float, ...] = ()


class ExperimentPlan(Model):
    plan_version: str = "1.0"
    question_version: str = "2.0"
    decision_id: str = "D1"
    seed: str = "lesson-d1-v1"
    minimum_validation_samples: int = Field(default=30, ge=2)
    max_extra_wrong_routes: int = Field(default=0, ge=0)
    max_extra_misses: int = Field(default=0, ge=0)
    required_latency_reduction: float = Field(default=0.1, ge=0, le=1)
    hard_constraint_new_violations: int | None = Field(default=None, ge=0)
    threshold_status: Literal["exploratory", "teacher_approved"] = "exploratory"
    e2e_status: Literal["not_run", "captured"] = "not_run"


def assigned_split(original_document_id: str, seed: str = "lesson-d1-v1") -> str:
    """All versions of one original document stay together, independent of order."""
    return "validation" if int(digest([seed, original_document_id])[:8], 16) % 2 else "debug"


def validate_comparison(cases: list[ExperimentCase], records: list[ReplayRecord], plan: ExperimentPlan):
    ids = {case.case_id: case for case in cases}
    if len(ids) != len(cases):
        raise ValueError("Duplicate case_id")
    groups: dict[str, str] = {}
    for case in cases:
        # Revalidate nested mutable dictionaries, even when passed model instances.
        ExperimentCase.model_validate(case.model_dump())
        if case.request.decision_id != plan.decision_id or case.request.question_version != plan.question_version:
            raise ValueError("Question/plan mismatch")
        prior = groups.setdefault(case.original_document_id, case.split)
        if prior != case.split:
            raise ValueError("Original document group leaks across splits")
        if case.split != assigned_split(case.original_document_id, plan.seed):
            raise ValueError("Case split does not match frozen group assignment")
    seen: set[tuple[str, str]] = set()
    seen_request_ids: set[str] = set()
    for record in records:
        case = ids.get(record.case_id)
        if case is None or (record.case_id, record.backend) in seen:
            raise ValueError("Unknown or duplicate replay result")
        seen.add((record.case_id, record.backend))
        result = record.result
        if (result.input_fingerprint, result.decision_id, result.question_version) != (case.request.input_fingerprint, case.request.decision_id, case.request.question_version):
            raise ValueError("Replay does not match frozen input/question")
        if result.outcome not in case.request.criteria and result.outcome != "abstain":
            raise ValueError("Replay outcome is outside frozen criteria")
        if not math.isfinite(result.latency_ms) or result.latency_ms < 0:
            raise ValueError("Invalid replay latency")
        if record.evidence_mode == "captured_real" and (not record.request_ids or len(record.request_ids) != record.attempts):
            raise ValueError("Captured real result requires all attempt request IDs")
        if record.evidence_mode == "captured_real":
            if not result.actual_model.strip() or result.actual_model.startswith(("rules", "simulated", "mock")):
                raise ValueError("Captured real result requires an actual model identity")
            for request_id in record.request_ids:
                if not request_id.strip() or request_id in seen_request_ids:
                    raise ValueError("Empty or reused captured request ID")
                seen_request_ids.add(request_id)
            for usage in record.attempt_usages or (result.usage,):
                if usage.actual_cost is not None and not (usage.currency or "").strip():
                    raise ValueError("Known captured cost requires a currency")
        if record.attempts > 1 and (len(record.attempt_usages) != record.attempts or len(record.attempt_latencies_ms) != record.attempts):
            raise ValueError("Retried records require usage and latency for every attempt")
        if record.attempt_usages and len(record.attempt_usages) != record.attempts:
            raise ValueError("Attempt usage count mismatch")
        if record.attempt_latencies_ms and (len(record.attempt_latencies_ms) != record.attempts or any(not math.isfinite(v) or v < 0 for v in record.attempt_latencies_ms)):
            raise ValueError("Invalid per-attempt latency")
        for usage in record.attempt_usages or (result.usage,):
            if usage.actual_cost is not None and (not math.isfinite(usage.actual_cost) or usage.actual_cost < 0):
                raise ValueError("Invalid recorded cost")
        if record.backend == "rules" and record.evidence_mode != "simulated":
            raise ValueError("Rules are not a paid model")


def percentile(values: list[float], percentile_value: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile_value
    lower, upper = math.floor(index), math.ceil(index)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def _metrics(cases: dict[str, ExperimentCase], records: list[ReplayRecord]) -> dict:
    known, wrong, abstentions, fallbacks, errors, retries = 0, 0, 0, 0, 0, 0
    fp: Counter = Counter()
    fn: Counter = Counter()
    confusion: Counter = Counter()
    costs: dict[str, float] = defaultdict(float)
    unknown_cost, input_tokens, output_tokens, unknown_tokens = 0, 0, 0, 0
    latencies = []
    for record in records:
        result, case = record.result, cases[record.case_id]
        observed = result.outcome if result.execution_status == "completed" else "abstain"
        abstain = observed in {"abstain", "insufficient_information"}
        abstentions += abstain
        fallbacks += result.fallback is not None
        errors += result.execution_status in {"failed", "timeout"}
        retries += record.attempts - 1
        latencies.append(sum(record.attempt_latencies_ms) if record.attempt_latencies_ms else result.latency_ms)
        if case.reference_label is not None and case.label_source not in {"draft", "unlabeled"}:
            known += 1
            confusion[(case.reference_label, observed)] += 1
            if not abstain and observed != case.reference_label:
                wrong += 1
                fp[observed] += 1
            if observed != case.reference_label:
                fn[case.reference_label] += 1
        for usage in record.attempt_usages or (result.usage,):
            if usage.actual_cost is None or not usage.currency:
                if record.backend != "rules":
                    unknown_cost += 1
            else:
                costs[usage.currency] += usage.actual_cost
            if usage.input_tokens is None or usage.output_tokens is None:
                unknown_tokens += 1
            input_tokens += usage.input_tokens or 0
            output_tokens += usage.output_tokens or 0
    count = len(records)
    return {"samples": count, "independently_labeled_samples": known, "wrong_routes": wrong,
            "wrong_route_rate": wrong / known if known else None,
            "false_positives_by_outcome": dict(fp), "misses_by_outcome": dict(fn),
            "confusion": [{"reference": ref, "observed": observed, "count": value} for (ref, observed), value in sorted(confusion.items())],
            "abstentions": abstentions, "abstention_rate": abstentions / count if count else None,
            "fallbacks": fallbacks, "errors": errors, "retries": retries,
            "latency_ms": {"p50": percentile(latencies, 0.5), "p95": percentile(latencies, 0.95),
                           "min": min(latencies) if latencies else None, "max": max(latencies) if latencies else None},
            "cost_by_currency": dict(costs), "unknown_cost_requests": unknown_cost,
            "input_tokens": input_tokens, "output_tokens": output_tokens, "unknown_token_requests": unknown_tokens,
            "actual_models": sorted({r.result.actual_model for r in records}),
            "evidence_modes": sorted({r.evidence_mode for r in records})}


def compare_replay(cases: list[ExperimentCase], records: list[ReplayRecord], plan: ExperimentPlan | None = None) -> dict:
    plan = plan or ExperimentPlan()
    validate_comparison(cases, records, plan)
    case_map = {case.case_id: case for case in cases}
    metrics = {split: {backend: _metrics(case_map, [record for record in records if record.backend == backend and case_map[record.case_id].split == split])
                       for backend in ("rules", "generic", "jev")} for split in ("debug", "validation")}
    paired = {backend: {r.case_id for r in records if r.backend == backend and case_map[r.case_id].split == "validation"} for backend in ("generic", "jev")}
    expected_validation = {case.case_id for case in cases if case.split == "validation"}
    missing_validation = {backend: sorted(expected_validation - paired[backend]) for backend in ("generic", "jev")}
    gaps = []
    if paired["generic"] != paired["jev"] or not paired["generic"]:
        gaps.append("Missing paired validation results on identical frozen cases")
    if any(missing_validation.values()):
        gaps.append("Frozen validation set is incomplete; a shared completed prefix cannot replace full coverage")
    valid_records = [r for r in records if case_map[r.case_id].split == "validation" and r.backend != "rules"]
    if not valid_records or any(r.evidence_mode != "captured_real" for r in valid_records):
        gaps.append("No complete captured-real generic/Jev comparison; simulated latency is not API performance")
    if any(r.result.execution_status != "completed" for r in valid_records):
        gaps.append("Non-completed validation results are abstentions, not successful model evidence")
    if any(r.result.fallback is not None for r in valid_records):
        gaps.append("Validation contains fallback decisions; no positive recommendation until an independent fallback-quality gate is approved")
    if any(any(v <= 0 for v in r.attempt_latencies_ms) if r.attempt_latencies_ms else r.result.latency_ms <= 0 for r in valid_records):
        gaps.append("Captured validation latency is zero or unmeasured; no efficiency conclusion is possible")
    if any(any(u.input_tokens is None or u.output_tokens is None or not (u.price_version or "").strip()
               for u in r.attempt_usages or (r.result.usage,)) for r in valid_records):
        gaps.append("Validation token usage or versioned pricing evidence is missing")
    def valid_distribution(record):
        probabilities = record.result.probabilities
        criteria = case_map[record.case_id].request.criteria
        return (bool(probabilities) and set(probabilities) == set(criteria) and
                all(type(p) in {int, float} and math.isfinite(p) and 0 <= p <= 1 for p in probabilities.values()) and
                abs(sum(probabilities.values()) - 1) <= 1e-5 and
                (record.result.outcome == "abstain" or probabilities.get(record.result.outcome, -1) >= max(probabilities.values()) - 1e-8))
    if any(not valid_distribution(record) for record in valid_records):
        gaps.append("Complete valid raw probability distributions are missing from validation evidence")
    if any(metrics["validation"][b]["independently_labeled_samples"] < plan.minimum_validation_samples for b in ("generic", "jev")):
        gaps.append("Insufficient independent validation labels/sample size")
    if plan.threshold_status != "teacher_approved":
        gaps.append("Quality thresholds are exploratory; no target-scope teacher validation")
    if plan.hard_constraint_new_violations is None or plan.e2e_status != "captured":
        gaps.append("End-to-end quality/timing comparison has not been captured")
    if any(metrics["validation"][b]["unknown_cost_requests"] for b in ("generic", "jev")):
        gaps.append("Unknown costs remain; retain reservations and reconcile before conclusions")
    conclusion = "evidence_insufficient"
    if not gaps:
        generic, jev = metrics["validation"]["generic"], metrics["validation"]["jev"]
        quality_ok = (plan.hard_constraint_new_violations == 0 and
            jev["wrong_routes"] - generic["wrong_routes"] <= plan.max_extra_wrong_routes and
            sum(jev["misses_by_outcome"].values()) - sum(generic["misses_by_outcome"].values()) <= plan.max_extra_misses)
        target = generic["latency_ms"]["p95"] * (1 - plan.required_latency_reduction)
        conclusion = "candidate_for_independent_review" if quality_ok and jev["latency_ms"]["p95"] <= target else "keep_disabled"
    return {"schema_version": "2", "mode": "offline_replay", "plan": plan.model_dump(mode="json"),
            "plan_hash": digest(plan), "input_hash": digest([case.model_dump(mode="json") for case in cases]),
            "records_hash": digest([record.model_dump(mode="json") for record in records]),
            "metrics": metrics, "recommendation": conclusion, "jev_enabled": False, "gaps": gaps,
            "validation_coverage": {"expected_case_ids": sorted(expected_validation), "missing_by_backend": missing_validation},
            "label_sources": dict(Counter(case.label_source for case in cases)),
            "cost_note": "Currencies remain separate; shadow costs include both models. No FX or provider promotion assumed.",
            "limitations": ["Generic model output is never the reference truth.",
                            "Teaching labels require target-scope teachers; draft labels excluded from accuracy metrics.",
                            "Node latency cannot establish end-to-end speedup.",
                            "Replay validates trace consistency, not the authenticity of externally supplied trace files."],
            "cases": [case.model_dump(mode="json") for case in cases],
            "records": [record.model_dump(mode="json") for record in records]}


async def demo_replay() -> tuple[list[ExperimentCase], list[ReplayRecord]]:
    """Synthetic plumbing examples only; no call to a generation provider."""
    cases, records = [], []
    for index, state in enumerate((
        {"allowed_paths": ["/blocks/0/question"], "explicit_edit_kind": "expression"},
        {"allowed_paths": ["/blocks/0/support"], "explicit_edit_kind": "teaching"},
        {"restructure": True}, {"intent": "make it better"},
    )):
        group = f"synthetic-original-{index}"
        request = DecisionRequestV2(state=state, criteria=D1_CRITERIA, input_fingerprint="pending")
        request = request.model_copy(update={"input_fingerprint": frozen_input_hash(request)})
        baseline = await RuleDecisionProvider().decide(request)
        case = ExperimentCase(case_id=f"synthetic-{index}", original_document_id=group,
            split=assigned_split(group), request=request, reference_label=baseline.outcome,
            label_source="draft", label_evidence="Synthetic engineering fixture, not a teacher assessment")
        cases.append(case)
        records.append(ReplayRecord(case_id=case.case_id, backend="rules", evidence_mode="simulated", result=baseline))
        for backend in ("generic", "jev"):
            result = baseline.model_copy(update={"actual_model": f"simulated-{backend}", "usage": ModelUsage(), "latency_ms": 0,
                                                "fallback": "offline_fixture_no_model_called"})
            records.append(ReplayRecord(case_id=case.case_id, backend=backend, evidence_mode="simulated", result=result))
    return cases, records


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, help="Frozen ExperimentCase JSON array")
    parser.add_argument("--records", type=Path, help="ReplayRecord JSON array")
    parser.add_argument("--plan", type=Path, help="Frozen ExperimentPlan JSON")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.cases) != bool(args.records):
        parser.error("--cases and --records must be supplied together")
    plan = ExperimentPlan.model_validate_json(args.plan.read_text(encoding="utf-8")) if args.plan else ExperimentPlan()
    if args.cases:
        cases = [ExperimentCase.model_validate(v) for v in json.loads(args.cases.read_text(encoding="utf-8"))]
        records = [ReplayRecord.model_validate(v) for v in json.loads(args.records.read_text(encoding="utf-8"))]
    else:
        cases, records = asyncio.run(demo_replay())
    result = compare_replay(cases, records, plan)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(f"Offline replay written: {args.output}; recommendation={result['recommendation']}; Jev remains off")


if __name__ == "__main__":
    main()
