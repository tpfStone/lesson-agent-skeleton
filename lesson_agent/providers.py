from __future__ import annotations

import asyncio
from typing import Protocol

from .contracts import *


class GenerationProvider(Protocol):
    provider_id: str
    model_id: str
    mode: Literal["simulated", "real", "unconfigured"]
    capabilities: tuple[str, ...]
    reservation_cost: float

    async def generate(self, request: GenerationRequest) -> StructuredGeneration: ...
    async def review(self, request: ReviewRequest) -> StructuredReview: ...


class DecisionProvider(Protocol):
    async def decide(self, request: DecisionRequest) -> DecisionBatch: ...


SIMULATED_USAGE = Usage(
    model_calls=1,
    input_tokens=0,
    output_tokens=0,
    actual_cost=0,
    billing_status="known",
)


class MockProvider:
    """Deterministic fixture model, NOT a semantic evaluator for real lessons."""

    provider_id = "mock-a"
    model_id = "mock-a/1"
    mode = "simulated"
    capabilities = ("structured_generation", "structured_review")
    reservation_cost = 0.0
    phrase = "选取材料信息并解释它如何支持结论。"

    def __init__(
        self,
        *,
        always_bad: bool = False,
        bad_blueprint: bool = False,
        delay: float = 0.001,
    ):
        self.always_bad = always_bad
        self.bad_blueprint = bad_blueprint
        self.delay = delay

    async def generate(self, request: GenerationRequest) -> StructuredGeneration:
        await asyncio.sleep(self.delay)
        value = request.input
        context = value.context
        if request.operation == "goals":
            output = GoalSet(
                version=f"goals-{value.blueprint_round}",
                goals=(
                    Goal(
                        goal_id="G1",
                        description=f"围绕“{context.constraints.task.topic}”提出解释并说明依据（待教师验证）。",
                        performance="explain_with_evidence",
                    ),
                ),
            )
        elif request.operation == "evidence":
            assert isinstance(value, EvidenceInput)
            bad = self.bad_blueprint and value.blueprint_round == 0
            output = EvidencePlan(
                version=f"evidence-{value.blueprint_round}",
                goal_version=value.goals.version,
                items=(
                    Evidence(
                        evidence_id="E1",
                        goal_id="G1",
                        task="抄写结论。" if bad else self.phrase,
                        performance=(
                            "copy_conclusion" if bad else "explain_with_evidence"
                        ),
                        collection="收集学生解释卡，并记录引用的材料信息。",
                        criterion="核对结论、材料依据及两者关系；标准待教师验证。",
                        feedback_action="若证据不足，圈出对应材料并重写解释。",
                    ),
                ),
            )
        elif request.operation == "brief":
            assert isinstance(value, BriefInput)
            total = context.constraints.duration_minutes
            minutes = (max(1, total // 5), max(1, total // 2))
            times = (*minutes, total - sum(minutes))
            activities = tuple(
                Activity(
                    block_id=f"A{i + 1}",
                    title=title,
                    minutes=times[i],
                    goal_ids=("G1",),
                    evidence_ids=("E1",),
                    teacher_action="呈现已提供材料；无材料时先由教师确认待补充材料。",
                    student_action=self.phrase,
                    question="你的解释是什么？哪些材料信息支持它？",
                    performance="explain_with_evidence",
                    feedback_action="补充材料依据后重写解释。",
                    support="可提供“结论—依据—联系”句架；适切性待核实。",
                    depends_on=() if i == 0 else (f"A{i}",),
                )
                for i, title in enumerate(("激活先备知识", "材料探究", "解释与反馈"))
            )
            output = DesignBrief(
                version=f"brief-{value.blueprint_round}",
                goal_version=value.goals.version,
                evidence_version=value.evidence.version,
                activities=activities,
                allowed_block_ids=context.constraints.allowed_block_ids,
            )
        else:
            assert isinstance(value, GenerationInput)
            if value.base is None:
                activities = list(value.brief.activities)
                # Intentional fixture defect: exercises a real bounded patch cycle.
                activities[-1] = activities[-1].model_copy(
                    update={"feedback_action": ""}
                )
                document = LessonDocument(
                    task=context.constraints.task,
                    duration_minutes=context.constraints.duration_minutes,
                    sections=request.profile.sections,
                    goals=value.goals,
                    evidence=value.evidence,
                    brief=value.brief,
                    activities=tuple(activities),
                    sources=context.content.sources,
                    assumptions=context.content.gaps
                    + context.learner.assumptions
                    + context.feasibility.unknowns,
                )
                output = ContentProposal(
                    base_version_id=None, base_content_hash=None, new_document=document
                )
            else:
                assert value.revision is not None
                patches = tuple(
                    Patch(
                        block_id=a.block_id,
                        replacement=a.model_copy(
                            update={
                                "feedback_action": (
                                    ""
                                    if self.always_bad
                                    else "依据反馈补充一条材料依据，重写解释后再次提交。"
                                )
                            }
                        ),
                    )
                    for a in value.base.document.activities
                    if a.block_id in value.revision.allowed_block_ids
                )
                output = ContentProposal(
                    base_version_id=value.base.version_id,
                    base_content_hash=value.base.content_hash,
                    patches=patches,
                )
        return StructuredGeneration(output=output, usage=SIMULATED_USAGE)

    async def review(self, request: ReviewRequest) -> StructuredReview:
        await asyncio.sleep(self.delay)
        value = request.input
        doc = value.version.document
        findings: list[Finding] = []
        for criterion in value.criteria:
            base = dict(
                criterion_id=criterion.criterion_id,
                criterion_version=criterion.version,
                severity=criterion.severity,
                evaluated_by="simulated",
            )
            if criterion.criterion_id == "ALIGN-EVIDENCE-01":
                for a in doc.activities:
                    ok = a.performance == "explain_with_evidence"
                    findings.append(
                        Finding(
                            **base,
                            conclusion="satisfied" if ok else "unsatisfied",
                            block_ids=(a.block_id,),
                            evidence_snippets=(a.student_action,),
                            reason="仅模拟核对样例的行为标签；实际任务的语义对齐待教师验证。",
                            suggested_change=(
                                None if ok else "返回证据设计，要求依据材料解释。"
                            ),
                        )
                    )
            elif criterion.criterion_id == "FEEDBACK-ACTION-01":
                for a in doc.activities:
                    ok = bool(a.feedback_action.strip())
                    findings.append(
                        Finding(
                            **base,
                            conclusion="satisfied" if ok else "unsatisfied",
                            block_ids=(a.block_id,),
                            evidence_snippets=(a.feedback_action or a.question,),
                            reason=(
                                "模拟样例存在反馈行动。"
                                if ok
                                else "缺少反馈后的学生行动。"
                            ),
                            suggested_change=(
                                None if ok else "补充依据反馈修改解释的行动。"
                            ),
                        )
                    )
            elif criterion.criterion_id == "SUPPORT-01":
                known = value.constraints.task.learner_information is not None
                findings.append(
                    Finding(
                        **base,
                        conclusion="satisfied" if known else "undetermined",
                        block_ids=tuple(a.block_id for a in doc.activities),
                        evidence_snippets=(doc.activities[0].support,),
                        reason=(
                            "样例已声明支架；真实适切性未验证。"
                            if known
                            else "缺少真实学情，无法判断支架适切性。"
                        ),
                        missing_information=() if known else ("真实学情",),
                    )
                )
            else:
                findings.append(
                    Finding(
                        **base,
                        conclusion="undetermined",
                        reason="此模拟后端未实现该语义条目。",
                        missing_information=("对应评估实现",),
                    )
                )
        return StructuredReview(
            output=ReviewResult(
                version_id=value.version.version_id,
                content_hash=value.version.content_hash,
                findings=tuple(findings),
            ),
            usage=SIMULATED_USAGE,
        )


class MockProviderB(MockProvider):
    provider_id = "mock-b"
    model_id = "mock-b/1"
    phrase = "先提出解释，再选取材料依据，说明依据与解释的联系。"


class UnconfiguredProvider:
    provider_id = "real-unconfigured"
    model_id = "none"
    mode = "unconfigured"
    capabilities = ()
    reservation_cost = 0.0

    async def generate(self, request: GenerationRequest) -> StructuredGeneration:
        return StructuredGeneration(
            output=None,
            usage=Usage(),
            error=ProviderError(
                code="REAL_PROVIDER_NOT_CONFIGURED",
                retryable=False,
                message="真实模型未接入",
            ),
        )

    async def review(self, request: ReviewRequest) -> StructuredReview:
        return StructuredReview(
            output=None,
            usage=Usage(),
            error=ProviderError(
                code="REAL_PROVIDER_NOT_CONFIGURED",
                retryable=False,
                message="真实模型未接入",
            ),
        )


class ProviderRegistry:
    def __init__(self):
        self.providers: dict[str, GenerationProvider] = {
            "mock-a": MockProvider(),
            "mock-b": MockProviderB(),
            "real": UnconfiguredProvider(),
        }

    def register(self, name: str, provider: GenerationProvider):
        if name in self.providers:
            raise ValueError("模型名称已注册")
        self.providers[name] = provider

    def resolve(self, name: str) -> GenerationProvider:
        return self.providers[name]


class FallbackDecisionProvider:
    def __init__(self, mode: str = "disabled"):
        self.mode = mode

    async def decide(self, request: DecisionRequest) -> DecisionBatch:
        if self.mode == "mock-timeout":
            await asyncio.sleep(10)
        return DecisionBatch(
            question_id=request.question_id,
            question_version=request.question_version,
            input_fingerprint=request.input_fingerprint,
            value="unknown",
            action="fallback",
            reason=(
                "Jev 未配置"
                if self.mode == "disabled"
                else "模拟结果不确定，执行全部适用评审"
            ),
            provider=self.mode,
            mode="unconfigured" if self.mode == "disabled" else "simulated",
            usage=Usage() if self.mode == "disabled" else SIMULATED_USAGE,
        )
