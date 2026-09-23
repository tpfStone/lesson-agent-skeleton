from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Callable

from .contracts import *
from .exporting import Exporter
from .nodes import build_nodes, changes_between, unresolved
from .policy import ExecutionPolicy
from .providers import FallbackDecisionProvider, ProviderRegistry
from .registry import NodeRegistry, load_catalog
from .runtime import ExecutionContext, NodeFailure, NodeRunner
from .storage import BudgetExceeded, RunClosed, Store


def empty_aggregate(criteria: tuple[Criterion, ...], reason: str) -> AggregationResult:
    return AggregationResult(
        check_status="incomplete",
        findings=(),
        accepted_work_ids=(),
        missing_work_ids=(),
        missing_criteria=tuple(
            f"{c.criterion_id}@{c.version}" for c in criteria if c.mandatory
        ),
        rejected_results=(reason,),
        conflicts=(),
    )


class LessonService:
    def __init__(
        self,
        database: str | Path = "runtime/lesson-agent.sqlite3",
        output: str | Path = "runtime/artifacts",
        *,
        providers=None,
        catalog=None,
        extend_nodes: (
            Callable[[NodeRegistry, tuple[Criterion, ...]], None] | None
        ) = None,
    ):
        self.store = Store(database)
        self.exporter = Exporter(self.store, output)
        self.providers = providers or ProviderRegistry()
        self.profiles, self.rubrics, self.prompts = catalog or load_catalog()
        self.extend_nodes = extend_nodes

    def configure(self, task: TaskInput, config: Configuration):
        provider = self.providers.resolve(config.provider)
        if provider.mode == "unconfigured":
            raise ValueError(
                "真实模型未配置；请明确选用 mock-a/mock-b 或注册真实适配器"
            )
        if provider.mode == "real":
            raise ValueError(
                "本阶段尚未实现真实内容来源标识及供应商费用接入；不允许冒充真实运行"
            )
        profile = self.profiles.resolve(config.profile)
        criteria = self.rubrics.resolve(profile, "review", task)
        # Required business dimensions cannot be deleted by a profile.
        if not {"R1", "R2", "R3", "R4"} <= {
            c.reviewer for c in criteria if c.mandatory
        }:
            raise ValueError("配置不能删除系统必查维度 R1–R4")
        registry = build_nodes(criteria, config.prompt_version)
        if self.extend_nodes:
            self.extend_nodes(registry, criteria)
        prompts = tuple(
            self.prompts.resolve(s.node_id, profile.version, config.prompt_version)
            for s in registry.specs()
            if s.provider_capabilities
        )
        snapshot = ConfigurationSnapshot(
            configuration=config,
            profile=profile,
            criteria=criteria,
            prompts=prompts,
            node_specs=registry.specs(),
            model_id=provider.model_id,
            model_mode=provider.mode,
        )
        return snapshot, registry, provider

    def create(
        self,
        task: TaskInput,
        config: Configuration = Configuration(),
        idempotency_key: str | None = None,
    ) -> str:
        task = TaskInput.model_validate(task)
        snapshot, _, _ = self.configure(task, config)
        run_id, _ = self.store.create_run(
            task, snapshot, idempotency_key or uuid.uuid4().hex
        )
        return run_id

    async def generate(
        self,
        task: TaskInput,
        config: Configuration = Configuration(),
        idempotency_key: str | None = None,
    ) -> dict:
        run_id = self.create(task, config, idempotency_key)
        await self.execute(run_id)
        return self.summary(run_id)

    async def _decision(self, ctx: ExecutionContext, task: TaskInput):
        mode = ctx.snapshot.configuration.decision_provider
        request = DecisionRequest(
            question_id="D1-scope-hint",
            question_version="1",
            input_fingerprint=digest(task),
            state=task,
            deadline_unix_ms=int((time.time() + 0.05) * 1000),
        )
        provider = FallbackDecisionProvider(mode)
        call_id = None
        ctx.guard()
        if mode != "disabled":
            call_id = self.store.reserve_call(
                ctx.run_id, "D1", ctx.snapshot.configuration.limits, 0
            )
        try:
            result = await asyncio.wait_for(
                provider.decide(request),
                timeout=min(0.05, ctx.deadline - time.monotonic()),
            )
            if (
                result.question_id,
                result.question_version,
                result.input_fingerprint,
            ) != (
                request.question_id,
                request.question_version,
                request.input_fingerprint,
            ):
                raise ValueError("decision_binding_mismatch")
            if call_id:
                self.store.settle_call(call_id, result.usage)
        except (TimeoutError, ValueError):
            if call_id:
                self.store.settle_call(call_id, None)
            result = DecisionBatch(
                question_id=request.question_id,
                question_version=request.question_version,
                input_fingerprint=request.input_fingerprint,
                value="unknown",
                action="fallback",
                reason="决策超时/无效，使用常规评审",
                provider=mode,
                mode="simulated",
                usage=Usage(actual_cost=None, billing_status="unknown"),
            )
        self.store.event(ctx.run_id, "decision_fallback", result)
        ctx.guard()

    async def execute(self, run_id: str):
        row = self.store.read_run(run_id)
        saved = ConfigurationSnapshot.model_validate(row["configuration"])
        task = TaskInput.model_validate(row["task"])
        snapshot, registry, provider = self.configure(task, saved.configuration)
        if snapshot != saved:
            raise ValueError("运行配置已变化；必须使用原快照对应的注册版本")
        if not self.store.claim(run_id):
            return
        ctx = ExecutionContext(
            run_id=run_id,
            snapshot=saved,
            store=self.store,
            provider=provider,
            prompts=self.prompts,
            deadline=time.monotonic() + saved.configuration.limits.task_timeout_seconds,
        )
        runner = NodeRunner(registry, ctx)
        criteria = saved.criteria
        aggregation = empty_aggregate(criteria, "not_yet_reviewed")
        version = None
        changes = ()
        status, reason = "completed", "workflow_finished_with_missing_reviews"
        delivery = None
        try:
            accepted = await runner.call("N00", task)
            new_context = await runner.call("N10", accepted)
            c = await runner.call("N20", new_context)
            await self._decision(ctx, task)
            prep = PrepareInput(constraints=c)
            prep_items = tuple(
                runner.work_item(n, prep, constraint_version=c.version)
                for n in ("N21", "N22", "N23")
            )
            prep_results = await runner.batch(
                ExpectedWorkSet(work_set_id=run_id + ":prepare", items=prep_items),
                {n: prep for n in ("N21", "N22", "N23")},
                saved.configuration.limits.concurrency,
            )
            for item, result in zip(prep_items, prep_results):
                if (
                    result.binding != item.binding
                    or result.execution_status != "completed"
                ):
                    raise NodeFailure(result)
            packets = {r.binding.node_id: r.payload for r in prep_results}
            context = await runner.call(
                "N24",
                BundleInput(
                    constraints=c,
                    content=packets["N21"],
                    learner=packets["N22"],
                    feasibility=packets["N23"],
                ),
                constraint_version=c.version,
            )
            goals = await runner.call(
                "N30", GoalInput(context=context), constraint_version=c.version
            )
            limits = saved.configuration.limits
            for blueprint_round in range(limits.blueprint_rounds + 1):
                evidence = await runner.call(
                    "N31",
                    EvidenceInput(
                        context=context, goals=goals, blueprint_round=blueprint_round
                    ),
                    constraint_version=c.version,
                )
                brief = await runner.call(
                    "N32",
                    BriefInput(
                        context=context,
                        goals=goals,
                        evidence=evidence,
                        blueprint_round=blueprint_round,
                    ),
                    constraint_version=c.version,
                )
                blueprint = BlueprintInput(
                    context=context,
                    goals=goals,
                    evidence=evidence,
                    brief=brief,
                    blueprint_round=blueprint_round,
                )
                verdict = await runner.call(
                    "N33",
                    blueprint,
                    constraint_version=c.version,
                    brief_version=brief.version,
                )
                if verdict.status == "ready":
                    break
                if (
                    verdict.status in {"needs_input", "incomplete"}
                    or blueprint_round == limits.blueprint_rounds
                ):
                    status = (
                        "waiting_input"
                        if verdict.status == "needs_input"
                        else "stopped"
                    )
                    reason = (
                        "blueprint_needs_input"
                        if status == "waiting_input"
                        else "blueprint_revision_limit"
                    )
                    aggregation = aggregation.model_copy(
                        update={"findings": verdict.findings}
                    )
                    self.store.event(run_id, "blueprint_unresolved", verdict)
                    self.store.finish(run_id, status, "incomplete", reason)
                    return
            revision = None
            prior_failure_signature = None
            for revision_round in range(limits.revision_rounds + 1):
                value = GenerationInput(
                    **blueprint.model_dump(), base=version, revision=revision
                )
                proposal = await runner.call(
                    "N40",
                    value,
                    constraint_version=c.version,
                    brief_version=brief.version,
                    base=version,
                )
                previous = version
                version = await runner.call(
                    "N41",
                    ApplyInput(
                        constraints=c,
                        proposal=proposal,
                        base=previous,
                        authorized_block_ids=(
                            revision.allowed_block_ids
                            if revision
                            else c.allowed_block_ids
                        ),
                        goals=goals,
                        evidence=evidence,
                        brief=brief,
                    ),
                    constraint_version=c.version,
                    brief_version=brief.version,
                    base=previous,
                )
                changes = changes_between(previous, version)
                aggregation = empty_aggregate(criteria, "candidate_not_yet_reviewed")
                review_input = ReviewInput(
                    version=version, constraints=c, criteria=criteria
                )
                rules = await runner.call(
                    "N42",
                    review_input,
                    constraint_version=c.version,
                    brief_version=brief.version,
                    base=version,
                )
                if rules.findings:
                    aggregation = empty_aggregate(
                        criteria, "program_validation_failed"
                    ).model_copy(update={"findings": rules.findings})
                    status, reason = "stopped", "program_validation_failed"
                    break
                # N50 is the explicit scheduler, driven by registry and rubric coverage.
                plan = await runner.call(
                    "N50",
                    ReviewSchedulingInput(
                        review=review_input, round_number=revision_round
                    ),
                    constraint_version=c.version,
                    brief_version=brief.version,
                    base=version,
                )
                review_inputs = {
                    i.binding.node_id: review_input.model_copy(
                        update={
                            "criteria": tuple(
                                x for x in criteria if x.reviewer == i.binding.node_id
                            )
                        }
                    )
                    for i in plan.expected.items
                }
                results = await runner.batch(
                    plan.expected, review_inputs, plan.concurrency
                )
                aggregation = await runner.call(
                    "N60",
                    AggregateInput(
                        expected=plan.expected,
                        results=results,
                        version=version,
                        criteria=criteria,
                    ),
                    constraint_version=c.version,
                    brief_version=brief.version,
                    base=version,
                )
                exhausted = next(
                    (
                        r
                        for r in results
                        if r.error_code in {"model_call_or_cost_limit", "task_deadline"}
                    ),
                    None,
                )
                if exhausted is not None:
                    status, reason = "stopped", exhausted.error_code
                    break
                revision = await runner.call(
                    "N70",
                    RevisionInput(
                        aggregation=aggregation,
                        constraints=c,
                        revision_round=revision_round,
                        max_rounds=limits.revision_rounds,
                    ),
                    constraint_version=c.version,
                    brief_version=brief.version,
                    base=version,
                )
                signature = digest([f.model_dump() for f in revision.findings])
                if revision.action == "revise":
                    if signature == prior_failure_signature:
                        status, reason = "stopped", "revision_stagnation"
                        break
                    if revision.reentry_node != "N40":
                        status, reason = (
                            "waiting_input",
                            "evidence_redesign_requires_followup",
                        )
                        break
                    prior_failure_signature = signature
                    continue
                if revision.action in {"stop", "needs_input"}:
                    status = "stopped" if revision.action == "stop" else "waiting_input"
                    reason = revision.stop_reason
                else:
                    reason = (
                        "workflow_finished"
                        if aggregation.check_status == "checks_satisfied"
                        else "workflow_finished_with_missing_reviews"
                    )
                break
            delivery = await runner.call(
                "N80",
                DeliveryInput(
                    version=version,
                    aggregation=aggregation,
                    run_status=status,
                    stop_reason=reason,
                    changes=changes,
                ),
                constraint_version=c.version,
                brief_version=brief.version,
                base=version,
            )
        except RunClosed:
            status, reason = "cancelled", "teacher_cancelled"
        except BudgetExceeded as exc:
            status, reason = "stopped", str(exc)
        except NodeFailure as exc:
            reason = exc.result.error_code or "node_failed"
            status = (
                "cancelled"
                if exc.result.execution_status == "cancelled"
                else (
                    "stopped"
                    if reason
                    in {"model_call_or_cost_limit", "task_deadline", "NODE_TIMEOUT"}
                    else "failed"
                )
            )
        except asyncio.CancelledError:
            self.store.cancel(run_id)
            status, reason = "cancelled", "process_task_cancelled"
        except Exception as exc:
            status, reason = "failed", "workflow_error"
            self.store.event(
                run_id,
                "workflow_error",
                {"type": type(exc).__name__, "message": str(exc)[:200]},
            )
        if self.store.read_run(run_id)["status"] == "cancelled":
            status, reason = "cancelled", "teacher_cancelled"
        if status in {"cancelled", "failed", "stopped"}:
            aggregation = aggregation.model_copy(update={"check_status": "incomplete"})
            delivery = None
            saved_versions = self.store.versions(run_id)
            if saved_versions and (
                version is None or saved_versions[-1].version_id != version.version_id
            ):
                version = saved_versions[-1]
                aggregation = empty_aggregate(criteria, reason)
        self.store.finish(run_id, status, aggregation.check_status, reason)
        if version is not None:
            if delivery is None:
                delivery = DeliverySnapshot(
                    run_id=run_id,
                    version=version,
                    configuration=saved,
                    run_status=status,
                    check_status=aggregation.check_status,
                    model_mode=provider.mode,
                    unresolved=unresolved(aggregation, version) + (reason,),
                    aggregation=aggregation,
                    changes=changes,
                    stop_reason=reason,
                )
            self.store.save_delivery(delivery)
            self.exporter.export(run_id)

    def summary(self, run_id: str) -> dict:
        row = self.store.read_run(run_id)
        versions = self.store.versions(run_id)
        return {
            "run_id": run_id,
            "run_status": row["status"],
            "check_status": row["check_status"],
            "teacher_status": "not_reviewed",
            "model_mode": row["configuration"]["model_mode"],
            "model_id": row["configuration"]["model_id"],
            "stop_reason": row["stop_reason"],
            "versions": [v.version_id for v in versions],
            "usage": self.store.usage(run_id),
            "exports": self.store.exports(run_id),
        }
