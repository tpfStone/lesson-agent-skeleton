"""Explicitly authorized, bounded decision collection using the product ledger.

Default CLI execution is a dry run with zero network requests. Paid collection
requires --execute-paid, --env-file, --pricing-file and --cases. Use JEV_MODE=shadow.
All requests share one ProductStore database, task limits and project budgets.
The output has replay-compatible .cases.json, .records.json and .plan.json siblings.
Injected transports produce simulated evidence, never captured-real claims.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
from dataclasses import asdict
import json
import math
from pathlib import Path
from time import perf_counter
import time
from typing import Any
from urllib.parse import urlsplit

from .contracts import canonical, digest
from .decision_experiments import ExperimentCase, ExperimentPlan, ReplayRecord, compare_replay, validate_comparison
from .model_backends import (
    DeepSeekProvider, GenericDecisionProvider, JevDecisionProvider, PriceSchedule,
    ProviderFailure, ProviderSettings, RuleDecisionProvider, decision_request_id, load_env,
)
from .product_contracts import (
    CallPermit, Conditions, DecisionRequestV2, DecisionResultV2, ModelRequest,
    ModelResponse, ModelUsage, ProductConfig, Route, TaskSpec,
)
from .product_store import ProductStore
from .storage import BudgetExceeded, RunClosed


class CollectionBlocked(ValueError):
    """Safe configuration/recovery message without credentials or vendor body."""


def _budgets(value: dict[str, float]) -> dict[str, float]:
    if not value or any(not isinstance(k, str) or not k.strip() or type(v) not in {int, float}
                        or not math.isfinite(v) or v <= 0 for k, v in value.items()):
        raise CollectionBlocked("Positive finite budgets with explicit currencies are required")
    return dict(value)


def _failure(request: DecisionRequestV2, model: str, code: str, latency: float, usage: ModelUsage | None = None):
    return DecisionResultV2(decision_id=request.decision_id, question_version=request.question_version,
        input_fingerprint=request.input_fingerprint, outcome="abstain", actual_model=model,
        usage=usage or ModelUsage(), execution_status="timeout" if code == "timeout" else "failed",
        fallback=code, latency_ms=latency)


class LiveExperimentCollector:
    """Sequential collection, durable evidence, no unknown-call automatic replay.

    Reusing experiment_id returns existing records without sending again.
    Interrupted runs return their saved partial evidence for operator reconciliation.
    A new experiment ID is an explicit new collection charged to the same ledger.
    """

    def __init__(self, store: ProductStore, generic: GenericDecisionProvider, jev: JevDecisionProvider,
                 *, scope: str, project_budgets: dict[str, float], experiment_budgets: dict[str, float],
                 max_calls: int = 100, active_timeout: float = 600):
        self.store, self.generic, self.jev = store, generic, jev
        self.scope = scope
        self.project_budgets, self.experiment_budgets = project_budgets, experiment_budgets
        self.max_calls, self.active_timeout = max_calls, active_timeout

    def _preflight(self, cases: list[ExperimentCase]):
        self.project_budgets = _budgets(self.project_budgets)
        self.experiment_budgets = _budgets(self.experiment_budgets)
        if not self.scope.strip():
            raise CollectionBlocked("Explicit material scope required")
        if self.jev.settings.jev_mode != "shadow":
            raise CollectionBlocked("Isolated Jev collection requires JEV_MODE=shadow")
        for provider in (self.generic.provider, self.jev):
            settings = provider.settings
            key = settings.deepseek_api_key if provider.name == "deepseek" else settings.ai_gateway_api_key if provider.name == "vercel-ai-gateway" else settings.jev_api_key
            if not settings.allow_paid_tests or provider.name not in settings.allowed_providers or settings.data_scope != self.scope or not key or settings.budget_amount <= 0:
                raise CollectionBlocked("Paid supplier, material scope, credential or budget authorization missing")
            endpoint = settings.deepseek_base_url if provider.name == "deepseek" else settings.jev_endpoint
            url = urlsplit(endpoint)
            if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise CollectionBlocked("Invalid configured supplier endpoint")
            price = provider.pricing
            if price is None or price.currency != settings.budget_currency:
                raise CollectionBlocked("Versioned price and authorized currency must match")
            currency = price.currency
            project_cap, task_cap = self.project_budgets.get(currency, 0), self.experiment_budgets.get(currency, 0)
            if not 0 < task_cap <= project_cap <= float(settings.budget_amount):
                raise CollectionBlocked("Experiment/project limits exceed or lack authorized supplier currency budget")
        # Validate every request before the first paid request to either backend.
        for case in cases:
            self.generic.estimate(case.request)
            self.jev.estimate(case.request)

    def _manifest(self, cases: list[ExperimentCase], plan: ExperimentPlan) -> dict[str, Any]:
        providers = []
        for provider in (self.generic.provider, self.jev):
            settings = provider.settings
            providers.append({"name": provider.name, "model": provider.model_id,
                "endpoint": settings.deepseek_base_url if provider.name == "deepseek" else settings.jev_endpoint,
                "price": {k: str(v) if v is not None else None for k, v in asdict(provider.pricing).items()},
                "evidence_mode": "simulated" if provider.transport is not None else "captured_real"})
        return {"cases": [case.model_dump(mode="json") for case in cases], "plan": plan.model_dump(mode="json"),
                "scope": self.scope, "providers": providers, "project_budgets": self.project_budgets,
                "experiment_budgets": self.experiment_budgets, "max_calls": self.max_calls,
                "active_timeout": self.active_timeout, "jev_min_probability": self.jev.min_probability}

    async def _heartbeat(self, run_id, lease):
        while True:
            await asyncio.sleep(5)
            self.store.heartbeat(run_id, lease)

    def _unknown_exists(self) -> bool:
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM p_calls c LEFT JOIN p_runs r ON c.run_id=r.run_id WHERE c.state='unknown' OR "
                "(c.state='sent' AND (r.run_id IS NULL OR r.status!='running' OR r.lease_until<?)) LIMIT 1", (time.time(),)).fetchone() is not None

    def _saved_records(self, run_id) -> list[ReplayRecord]:
        found = {}
        events = self.store.events(run_id)
        mapping, attempts = {}, {}
        manifest = next((e["payload"] for e in events if e["kind"] == "experiment_manifest"), {})
        evidence_modes = {"generic": manifest.get("providers", [{}])[0].get("evidence_mode", "simulated"),
                          "jev": manifest.get("providers", [{}, {}])[-1].get("evidence_mode", "simulated")}
        for event in events:
            if event["kind"] == "experiment_record":
                record = ReplayRecord.model_validate(event["payload"])
                found[(record.case_id, record.backend)] = record
            elif event["kind"] == "experiment_request_mapping":
                mapping[event["payload"]["ledger_request_id"]] = event["payload"]
            elif event["kind"] == "experiment_attempt_result":
                attempts[event["payload"]["ledger_request_id"]] = DecisionResultV2.model_validate(event["payload"]["result"])
        groups = {}
        for request_id, result in attempts.items():
            trace = mapping[request_id]
            groups.setdefault((trace["case_id"], trace["backend"]), []).append((trace["attempt"], request_id, result))
        for (case_id, backend), rows in groups.items():
            if (case_id, backend) in found:
                continue
            rows.sort()
            found[(case_id, backend)] = ReplayRecord(case_id=case_id, backend=backend, evidence_mode=evidence_modes[backend],
                result=rows[-1][2], attempts=len(rows), request_ids=tuple(r[1] for r in rows),
                attempt_usages=tuple(r[2].usage for r in rows), attempt_latencies_ms=tuple(r[2].latency_ms for r in rows))
        return list(found.values())

    async def _collect_backend(self, run_id, lease, case: ExperimentCase, backend: str) -> ReplayRecord:
        provider = self.generic if backend == "generic" else self.jev
        transport_provider = provider.provider if backend == "generic" else provider
        # Runtime identity distinguishes repeated semantic inputs while keeping
        # exactly the same state/question/criteria/fingerprint for both models.
        request = DecisionRequestV2.model_validate_json(case.request.model_dump_json()).model_copy(
            update={"run_id": f"{run_id}:{case.case_id}"})
        ids, usages, latencies = [], [], []
        result = None
        for attempt in (1, 2):
            self.store.guard(run_id, lease)
            if self._unknown_exists():
                raise CollectionBlocked("unknown_usage_requires_reconciliation")
            provider_id = decision_request_id(request, attempt=attempt)
            ledger_id = f"{run_id}:{backend}:{provider_id}"
            amount, currency, price_version = provider.estimate(request)
            model_request = ModelRequest(request_id=ledger_id, operation="decision", input=request.model_dump(mode="json"),
                output_schema=DecisionResultV2.model_json_schema(), instructions="Frozen isolated decision experiment",
                profile_id="generic-trial", profile_version="2.0", prompt_version=request.question_version,
                max_output_tokens=1200, timeout_seconds=120)
            fingerprint = digest({"case": case.case_id, "backend": backend, "request": request.model_dump(mode="json")})
            self.store.reserve(run_id, lease, model_request, provider.name, fingerprint, attempt,
                amount, currency, price_version, self.project_budgets, global_unknown_guard=True)
            self.store.event(run_id, "experiment_request_mapping", {"case_id": case.case_id, "backend": backend,
                "ledger_request_id": ledger_id, "provider_request_id": provider_id, "provider": provider.name,
                "input_fingerprint": request.input_fingerprint, "attempt": attempt})
            token = CallPermit(request_id=provider_id, provider=provider.name, reserved_amount=amount,
                currency=currency, scope=self.scope)
            started = perf_counter()
            try:
                # The run-wide timeout fences all calls; lease checks prevent a
                # cancelled or obsolete collector from scheduling another one.
                returned = await provider.decide(request, token, request_id=provider_id)
                result = provider.observations[request.input_fingerprint] if backend == "jev" else returned
            except asyncio.CancelledError:
                result = _failure(request, provider.model_id, "collection_cancelled_unknown", (perf_counter() - started) * 1000)
                self.store.event(run_id, "experiment_attempt_result", {"ledger_request_id": ledger_id,
                    "result": result.model_dump(mode="json")})
                self.store.settle(ledger_id, None, error="collection_cancelled_unknown")
                raise
            except ProviderFailure as exc:
                result = _failure(request, provider.model_id, exc.code, (perf_counter() - started) * 1000, exc.usage)
            except Exception:
                # Unexpected post-send failure is unknown, never zero cost.
                result = _failure(request, provider.model_id, "collector_response_failure", (perf_counter() - started) * 1000)
            elapsed = (perf_counter() - started) * 1000
            result = result.model_copy(update={"latency_ms": max(result.latency_ms, elapsed)})
            ids.append(ledger_id); usages.append(result.usage); latencies.append(result.latency_ms)
            # Persist the complete observed response before settlement, including
            # failed decisions. A crash cannot be mistaken for permission to resend.
            self.store.event(run_id, "experiment_attempt_result", {"ledger_request_id": ledger_id,
                "result": result.model_dump(mode="json")})
            response = ModelResponse(output={"decision": result.model_dump(mode="json")}, actual_model=result.actual_model,
                usage=result.usage, latency_ms=result.latency_ms) if result.execution_status == "completed" else None
            self.store.settle(ledger_id, response, error=result.fallback, usage=result.usage)
            retryable = result.fallback in {"rate_limited", "provider_unavailable", "truncated", "empty_output", "invalid_json",
                "schema_invalid", "invalid_distribution", "invalid_probability", "malformed_response"}
            if result.usage.actual_cost is None or not retryable or result.execution_status == "completed":
                break
        return ReplayRecord(case_id=case.case_id, backend=backend,
            evidence_mode="simulated" if transport_provider.transport is not None else "captured_real",
            result=result, attempts=len(ids), request_ids=tuple(ids), attempt_usages=tuple(usages), attempt_latencies_ms=tuple(latencies))

    async def collect(self, cases: list[ExperimentCase], plan: ExperimentPlan | None = None, *,
                      experiment_id: str = "default", execute_paid: bool = False) -> dict:
        plan = plan or ExperimentPlan()
        cases = [ExperimentCase.model_validate(case.model_dump()) for case in cases]
        validate_comparison(cases, [], plan)
        if not experiment_id.strip() or len(experiment_id) > 100:
            raise CollectionBlocked("Experiment ID must contain 1–100 characters")
        rules = [ReplayRecord(case_id=case.case_id, backend="rules", evidence_mode="simulated",
            result=await RuleDecisionProvider().decide(case.request)) for case in cases]
        if not execute_paid:
            return self._output(cases, plan, rules, None, "dry_run_no_network")
        if not cases or len(cases) > 100 or len(canonical([c.model_dump() for c in cases])) > 2_000_000:
            raise CollectionBlocked("Paid collection requires 1–100 bounded frozen cases")
        self._preflight(cases)
        manifest = self._manifest(cases, plan)
        manifest_hash = digest(manifest)
        config = ProductConfig(provider="isolated-decision-experiment", budgets=self.experiment_budgets,
            max_calls=self.max_calls, active_timeout=self.active_timeout, concurrency=1, retries=1, jev_mode="shadow")
        task = TaskSpec(conditions=Conditions(subject="工程对照", grade="非教学专业验证", topic="Jev " + plan.decision_id,
            requirements=("冻结实验方案: " + manifest_hash,)))
        route = Route(path="standard", variant="isolated_decision_experiment", reason_codes=("explicit_paid_collection",), input_fingerprint=manifest_hash)
        run_id = self.store.create("isolated-experiments", task, config, route, "experiment-" + experiment_id)
        existing = self.store.events(run_id)
        if existing:
            # Re-running is an evidence replay. Interrupted/partial runs require
            # explicit reconciliation/new experiment identity, never blind resend.
            return self._output(cases, plan, self._saved_records(run_id), run_id, "existing_collection_no_resend")
        lease = self.store.acquire(run_id)
        if not lease:
            raise CollectionBlocked("Experiment is owned by another worker or already closed")
        self.store.event(run_id, "experiment_manifest", manifest)
        for record in rules:
            self.store.event(run_id, "experiment_record", record.model_dump(mode="json"))
        status, reason = "completed", "collection_complete"
        heartbeat = asyncio.create_task(self._heartbeat(run_id, lease))
        try:
            async with asyncio.timeout(self.active_timeout):
                for case in cases:
                    for backend in ("generic", "jev"):
                        record = await self._collect_backend(run_id, lease, case, backend)
                        self.store.guard(run_id, lease)
                        self.store.event(run_id, "experiment_record", record.model_dump(mode="json"))
                        if record.result.usage.actual_cost is None:
                            raise CollectionBlocked("unknown_usage_requires_reconciliation")
        except (CollectionBlocked, BudgetExceeded, RunClosed) as exc:
            status, reason = "stopped", str(exc)
        except TimeoutError:
            status, reason = "stopped", "experiment_active_timeout"
        except asyncio.CancelledError:
            status, reason = "cancelled", "collection_cancelled"
            raise
        except Exception:
            status, reason = "failed", "collection_internal_error_requires_review"
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, RunClosed, BudgetExceeded):
                await heartbeat
            self.store.finish(run_id, lease, status, "incomplete", reason)
        return self._output(cases, plan, self._saved_records(run_id), run_id, reason)

    def _output(self, cases, plan, records, run_id, reason):
        mapping = [e["payload"] for e in self.store.events(run_id) if e["kind"] == "experiment_request_mapping"] if run_id else []
        status = self.store.read(run_id)["status"] if run_id else "not_started"
        ledger = self.store.usage(run_id) if run_id else {"model_calls": 0, "by_currency": {}}
        replay = compare_replay(cases, records, plan)
        collection_gaps = []
        if status != "completed":
            collection_gaps.append("Collection has not completed; persisted records cannot establish a positive recommendation")
        if run_id and self._unknown_exists():
            collection_gaps.append("Shared ledger contains unknown or expired sent usage; reconcile before conclusions")
        if collection_gaps:
            replay["gaps"].extend(collection_gaps)
            replay["recommendation"] = "evidence_insufficient"
        return {"schema_version": "2", "run_id": run_id, "reason": reason, "scope": self.scope,
            "execution_status": status,
            "cases": [case.model_dump(mode="json") for case in cases], "plan": plan.model_dump(mode="json"),
            "records": [record.model_dump(mode="json") for record in records], "request_mapping": mapping,
            "ledger": ledger,
            "replay": replay,
            "evidence_note": "No teaching validation or end-to-end speedup follows from this collection. Jev stays isolated; inspect missing evidence.",
            "provider_id_note": "provider_request_id is the adapter/permit identity; supplier-generated HTTP IDs are not exposed by the frozen provider contract."}


def write_collection(result: dict, output: Path):
    output.parent.mkdir(parents=True, exist_ok=True)
    documents = {output: result}
    for name in ("cases", "records", "plan", "replay"):
        documents[output.with_name(output.stem + "." + name + ".json")] = result[name]
    for path, value in documents.items():
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-paid", action="store_true")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--pricing-file", type=Path)
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--db", type=Path, default=Path("runtime/lesson-agent.sqlite3"))
    parser.add_argument("--experiment-id", default="default")
    parser.add_argument("--output", type=Path, default=Path("runtime/experiments/collection.json"))
    parser.add_argument("--max-calls", type=int, default=100)
    parser.add_argument("--active-timeout", type=float, default=600)
    args = parser.parse_args(argv)
    if args.execute_paid and not all((args.env_file, args.pricing_file, args.cases)):
        parser.error("--execute-paid requires --env-file, --pricing-file and --cases")
    try:
        cases = [ExperimentCase.model_validate(v) for v in json.loads(args.cases.read_text(encoding="utf-8-sig"))] if args.cases else []
        plan = ExperimentPlan.model_validate_json(args.plan.read_text(encoding="utf-8-sig")) if args.plan else ExperimentPlan()
        # A dry run never reads credentials, even if an env-file flag was supplied.
        settings = ProviderSettings()
        prices, projects, experiments = {}, {}, {}
        if args.execute_paid:
            load_env(args.env_file)
            settings = ProviderSettings.from_env()
            pricing = json.loads(args.pricing_file.read_text(encoding="utf-8-sig"))
            prices = {name: PriceSchedule(**value) for name, value in pricing.get("providers", {}).items()}
            projects = pricing.get("project_budgets", {})
            experiments = pricing.get("experiment_budgets", {})
        generic = GenericDecisionProvider(DeepSeekProvider(settings, pricing=prices.get("deepseek")))
        jev = JevDecisionProvider(settings, pricing=prices.get(settings.jev_provider))
        collector = LiveExperimentCollector(ProductStore(args.db), generic, jev, scope=settings.data_scope,
            project_budgets=projects, experiment_budgets=experiments, max_calls=args.max_calls, active_timeout=args.active_timeout)
        result = asyncio.run(collector.collect(cases, plan, experiment_id=args.experiment_id, execute_paid=args.execute_paid))
        write_collection(result, args.output)
        print(f"Collection result: {result['reason']}; {result['ledger']['model_calls']} requests; Jev remains isolated")
        return 0
    except (ValueError, TypeError, ArithmeticError, KeyError, OSError, ProviderFailure):
        # Do not echo dotenv values, request material or vendor errors in CLI logs.
        print("Collection blocked: inspect authorization, files, frozen inputs and ledger; no unbudgeted requests allowed.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
