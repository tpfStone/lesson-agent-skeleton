from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable

from pydantic import BaseModel, ValidationError

from .contracts import *
from .providers import GenerationProvider
from .registry import NodeRegistry, PromptRegistry
from .storage import BudgetExceeded, RunClosed, Store


class ProviderFailure(RuntimeError):
    def __init__(self, error: ProviderError):
        self.code = error.code
        self.retryable = error.retryable
        super().__init__(error.message)


class NodeFailure(RuntimeError):
    def __init__(self, result: NodeResult):
        self.result = result
        super().__init__(result.error_code or result.execution_status)


@dataclass
class ExecutionContext:
    run_id: str
    snapshot: ConfigurationSnapshot
    store: Store
    provider: GenerationProvider
    prompts: PromptRegistry
    deadline: float
    attempt_id: str = ""
    node_id: str = ""
    call_usage: list[Usage] = field(default_factory=list)

    def guard(self):
        if self.store.run_status(self.run_id) != "running":
            raise RunClosed("cancelled_or_closed")
        if time.monotonic() >= self.deadline:
            raise BudgetExceeded("task_deadline")

    def call_contract(self, node_id: str, capability: str, phase: Phase) -> dict:
        self.guard()
        if capability not in self.provider.capabilities:
            raise ProviderFailure(
                ProviderError(
                    code="MISSING_PROVIDER_CAPABILITY",
                    retryable=False,
                    message="当前模型未配置所需能力",
                )
            )
        config = self.snapshot.configuration
        prompt = self.prompts.resolve(
            node_id, self.snapshot.profile.version, config.prompt_version
        )
        remaining = min(
            config.limits.node_timeout_seconds, self.deadline - time.monotonic()
        )
        return dict(
            required_capabilities=(capability,),
            deadline_unix_ms=int((time.time() + remaining) * 1000),
            max_cost=self.provider.reservation_cost,
            prompt=prompt,
            profile=self.snapshot.profile,
            criteria=tuple(
                c for c in self.snapshot.criteria if phase in c.phase_actions
            ),
        )

    async def invoke(self, request: GenerationRequest | ReviewRequest):
        self.guard()
        call_id = self.store.reserve_call(
            self.run_id,
            self.attempt_id,
            self.snapshot.configuration.limits,
            self.provider.reservation_cost,
        )
        try:
            if isinstance(request, GenerationRequest):
                raw = await self.provider.generate(request)
                response = StructuredGeneration.model_validate(raw)
            else:
                raw = await self.provider.review(request)
                response = StructuredReview.model_validate(raw)
            self.store.settle_call(
                call_id, response.usage, failed=response.error is not None
            )
            self.call_usage.append(response.usage)
            if response.error:
                raise ProviderFailure(response.error)
            self.guard()
            return response.output
        except BaseException:
            # Already-settled calls are not changed by this update.
            self.store.settle_call(call_id, None)
            raise


class NodeRunner:
    def __init__(self, registry: NodeRegistry, context: ExecutionContext):
        self.registry = registry
        self.context = context
        self.sequence = 0

    def work_item(
        self,
        node_id: str,
        value: BaseModel,
        *,
        constraint_version=None,
        brief_version=None,
        base: LessonVersion | None = None,
    ) -> WorkItem:
        self.sequence += 1
        spec = self.registry.entries[node_id].spec
        config_hash = digest(self.context.snapshot)
        return WorkItem(
            binding=Binding(
                run_id=self.context.run_id,
                work_item_id=f"{self.context.run_id}:{self.sequence}:{node_id}",
                node_id=node_id,
                spec_version=spec.spec_version,
                input_fingerprint=digest(
                    {"input": value.model_dump(mode="json"), "config": config_hash}
                ),
                base_version_id=base.version_id if base else None,
                content_hash=base.content_hash if base else None,
                constraint_version=constraint_version,
                brief_version=brief_version,
                configuration_hash=config_hash,
            ),
            required=True,
        )

    async def _bounded(self, coroutine: Awaitable, seconds: float):
        task = asyncio.create_task(coroutine)
        expires = time.monotonic() + seconds
        try:
            while not task.done():
                self.context.guard()
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("node_deadline")
                await asyncio.wait({task}, timeout=min(0.01, remaining))
            self.context.guard()
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                # Consume late exceptions; never accept a late payload. A real
                # adapter must honor cancellation, but may still incur costs.
                task.add_done_callback(
                    lambda t: None if t.cancelled() else t.exception()
                )
                await asyncio.sleep(0)

    async def execute(self, item: WorkItem, value: BaseModel) -> NodeResult:
        entry = self.registry.entries[item.binding.node_id]
        value = entry.input_type.model_validate(value.model_dump(mode="json"))
        expected_hash = digest(
            {
                "input": value.model_dump(mode="json"),
                "config": digest(self.context.snapshot),
            }
        )
        if expected_hash != item.binding.input_fingerprint:
            raise ValueError("分发时输入指纹不一致")
        limits = self.context.snapshot.configuration.limits
        for attempt in range(1, limits.retries + 2):
            self.context.guard()
            attempt_id = self.context.store.start_attempt(
                self.context.run_id, item.binding.work_item_id, attempt
            )
            ctx = ExecutionContext(
                run_id=self.context.run_id,
                snapshot=self.context.snapshot,
                store=self.context.store,
                provider=self.context.provider,
                prompts=self.context.prompts,
                deadline=self.context.deadline,
                attempt_id=attempt_id,
                node_id=entry.spec.node_id,
            )
            started = time.monotonic()
            status, error, payload, retryable = "completed", None, None, False
            try:
                raw = await self._bounded(
                    entry.executor.execute(value, ctx),
                    min(
                        limits.node_timeout_seconds,
                        self.context.deadline - time.monotonic(),
                    ),
                )
                payload = entry.output_type.model_validate(raw)
            except TimeoutError:
                status, error, retryable = "timeout", "NODE_TIMEOUT", True
            except RunClosed:
                status, error = "cancelled", "RUN_CLOSED"
            except asyncio.CancelledError:
                status, error = "cancelled", "EXECUTION_CANCELLED"
            except BudgetExceeded as exc:
                status, error = "failed", str(exc)
            except ProviderFailure as exc:
                status, error, retryable = "failed", exc.code, exc.retryable
            except (ValueError, TypeError, ValidationError) as exc:
                status, error = "failed", "CONTRACT_OR_AUTHORIZATION_ERROR"
                self.context.store.event(
                    ctx.run_id,
                    "node_error",
                    {"node": ctx.node_id, "type": type(exc).__name__},
                )
            except Exception as exc:
                status, error = "failed", "EXECUTOR_ERROR"
                self.context.store.event(
                    ctx.run_id,
                    "node_error",
                    {"node": ctx.node_id, "type": type(exc).__name__},
                )
            coverage = ()
            if status == "completed" and isinstance(payload, ReviewResult):
                coverage = tuple(
                    sorted(
                        {
                            f"{f.criterion_id}@{f.criterion_version}"
                            for f in payload.findings
                        }
                    )
                )
            model_node = bool(entry.spec.provider_capabilities)
            usage_rows = [
                r
                for r in self.context.store.usage(ctx.run_id)["entries"]
                if r["attempt_id"] == attempt_id
            ]
            usage = Usage(
                model_calls=len(usage_rows),
                actual_cost=(
                    sum(r["actual"] for r in usage_rows)
                    if all(r["actual"] is not None for r in usage_rows)
                    else None
                ),
                reserved_cost=sum(r["reserved"] for r in usage_rows),
                billing_status=(
                    "unknown"
                    if any(r["actual"] is None for r in usage_rows)
                    else ("known" if usage_rows else "not_applicable")
                ),
            )
            result = NodeResult[entry.output_type](
                binding=item.binding,
                attempt_id=attempt_id,
                attempt_number=attempt,
                execution_status=status,
                payload=payload if status == "completed" else None,
                coverage=coverage,
                issues=(),
                usage=usage,
                provenance=Provenance(
                    provider=ctx.provider.provider_id if model_node else "program",
                    model_version=ctx.provider.model_id if model_node else "1",
                    mode=ctx.provider.mode if model_node else "program",
                    prompt_version=entry.spec.prompt_version,
                    rubric_versions=item.criterion_refs or entry.spec.rubric_versions,
                    configuration_hash=digest(ctx.snapshot),
                ),
                elapsed_ms=(time.monotonic() - started) * 1000,
                error_code=error,
            )
            if not self.context.store.finish_attempt(result):
                raise RunClosed("late_result_rejected")
            if status == "completed" or not retryable or attempt > limits.retries:
                return result
        raise AssertionError("unreachable")

    async def call(self, node_id: str, value: BaseModel, **bindings):
        self.context.guard()
        item = self.work_item(node_id, value, **bindings)
        expected = ExpectedWorkSet(
            work_set_id=item.binding.work_item_id + ":set", items=(item,)
        )
        self.context.store.record_work_set(self.context.run_id, expected)
        result = await self.execute(item, value)
        if result.execution_status != "completed":
            raise NodeFailure(result)
        return result.payload

    async def batch(
        self, expected: ExpectedWorkSet, inputs: dict[str, BaseModel], concurrency: int
    ) -> tuple[NodeResult, ...]:
        self.context.guard()
        self.context.store.record_work_set(self.context.run_id, expected)
        semaphore = asyncio.Semaphore(concurrency)

        async def work(item):
            async with semaphore:
                self.context.guard()
                return await self.execute(item, inputs[item.binding.node_id])

        tasks = [
            asyncio.create_task(work(item))
            for item in expected.items
            if item.executor_available
        ]
        try:
            return tuple(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
