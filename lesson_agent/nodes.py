from __future__ import annotations

from typing import Awaitable, Callable

from .contracts import *
from .policy import ExecutionPolicy, ResultAggregator, RevisionPlanner, RuleEvaluator
from .registry import NodeRegistry
from .runtime import ExecutionContext


class FunctionExecutor:
    def __init__(self, fn: Callable):
        self.fn = fn

    async def execute(self, value, context):
        return self.fn(value, context)


class GenerateExecutor:
    def __init__(self, operation: str, phase: Phase):
        self.operation = operation
        self.phase = phase

    async def execute(self, value, context: ExecutionContext):
        request = GenerationRequest(
            operation=self.operation,
            input=value,
            **context.call_contract(
                context.node_id, "structured_generation", self.phase
            ),
        )
        return await context.invoke(request)


class ReviewExecutor:
    async def execute(
        self, value: ReviewInput, context: ExecutionContext
    ) -> ReviewResult:
        request = ReviewRequest(
            input=value,
            **context.call_contract(context.node_id, "structured_review", "review"),
        )
        return await context.invoke(request)


def constraints(value: NewContext, ctx: ExecutionContext) -> Constraints:
    duration = (
        value.task.duration_minutes or ctx.snapshot.profile.default_duration_minutes
    )
    seed = {
        "task": value.task.model_dump(mode="json"),
        "profile": ctx.snapshot.profile.model_dump(mode="json"),
    }
    return Constraints(
        version="constraints-" + digest(seed)[:16],
        task=value.task,
        duration_minutes=duration,
        duration_source=(
            "teacher" if value.task.duration_minutes else "trial_profile_default"
        ),
        allowed_block_ids=("A1", "A2", "A3"),
    )


def content(value: PrepareInput, ctx: ExecutionContext) -> ContentPacket:
    task = value.constraints.task
    return ContentPacket(
        concepts=(task.topic,),
        sources=task.sources,
        gaps=(
            ()
            if task.sources
            else ("未提供教材/课标/材料来源；不能声称已核验正式依据。",)
        ),
    )


def learner(value: PrepareInput, ctx: ExecutionContext) -> LearnerPacket:
    info = value.constraints.task.learner_information
    return LearnerPacket(
        known=(info,) if info else (),
        prerequisites=("阅读材料与表达解释所需先备知识待确认。",),
        support_suggestions=("试验建议：提供解释句架，再逐步撤除；待教师验证。",),
        assumptions=(
            () if info else ("未提供真实学情；学习支持为待验证建议，非班级事实。",)
        ),
    )


def feasibility(value: PrepareInput, ctx: ExecutionContext) -> FeasibilityPacket:
    c = value.constraints
    return FeasibilityPacket(
        duration_minutes=c.duration_minutes,
        resources=c.task.resources,
        allowed_block_ids=c.allowed_block_ids,
        unknowns=(
            ()
            if c.task.resources is not None
            else ("资源条件未知；样例不假定设备已具备。",)
        ),
    )


def rule_request(
    value: BlueprintInput | ReviewInput, ctx: ExecutionContext
) -> RuleRequest:
    if isinstance(value, ReviewInput):
        d = value.version.document
        return RuleRequest(
            phase="review",
            constraints=value.constraints,
            profile=ctx.snapshot.profile,
            goals=d.goals,
            evidence=d.evidence,
            brief=d.brief,
            activities=d.activities,
            sections=d.sections,
            sources=d.sources,
        )
    return RuleRequest(
        phase="blueprint",
        constraints=value.context.constraints,
        profile=ctx.snapshot.profile,
        goals=value.goals,
        evidence=value.evidence,
        brief=value.brief,
        activities=value.brief.activities,
        sections=ctx.snapshot.profile.sections,
        sources=value.context.content.sources,
    )


def blueprint_check(value: BlueprintInput, ctx: ExecutionContext) -> BlueprintVerdict:
    findings = RuleEvaluator().evaluate(rule_request(value, ctx)).findings
    status = "ready"
    if findings:
        status = (
            "needs_input"
            if any(
                f.criterion_id in {"SYS-RESOURCES", "SYS-AUTH", "SYS-SOURCES"}
                for f in findings
            )
            else "revise"
        )
    return BlueprintVerdict(status=status, findings=findings)


def apply_content(value: ApplyInput, ctx: ExecutionContext) -> LessonVersion:
    ctx.guard()
    proposal, base, c = value.proposal, value.base, value.constraints
    if not set(value.authorized_block_ids) <= set(c.allowed_block_ids):
        raise ValueError("非法扩大修改授权")
    if base is None:
        if (
            proposal.base_version_id is not None
            or proposal.base_content_hash is not None
            or proposal.new_document is None
            or proposal.patches
        ):
            raise ValueError("新建提案结构不合法")
        document = proposal.new_document
        if (
            document.task != c.task
            or document.duration_minutes != c.duration_minutes
            or document.goals != value.goals
            or document.evidence != value.evidence
            or document.brief != value.brief
        ):
            raise ValueError("生成器改变教学身份或已确认蓝图")
    else:
        if (
            proposal.base_version_id != base.version_id
            or proposal.base_content_hash != base.content_hash
        ):
            raise ValueError("补丁基础版本或摘要不匹配")
        if proposal.new_document is not None or not proposal.patches:
            raise ValueError("修订必须提供局部补丁")
        blocks = {a.block_id: a for a in base.document.activities}
        touched: set[str] = set()
        for patch in proposal.patches:
            if patch.block_id in touched:
                raise ValueError("重叠提案不能直接覆盖")
            touched.add(patch.block_id)
            if (
                patch.block_id not in value.authorized_block_ids
                or patch.block_id not in blocks
                or patch.block_id in c.locked_block_hashes
            ):
                raise ValueError("补丁越权或修改原样锁")
            if patch.replacement.block_id != patch.block_id:
                raise ValueError("补丁不能更换活动 ID")
            blocks[patch.block_id] = patch.replacement
        document = base.document.model_copy(
            update={
                "activities": tuple(
                    blocks[a.block_id] for a in base.document.activities
                )
            }
        )
    if {a.block_id for a in document.activities} != set(c.allowed_block_ids):
        raise ValueError("活动集合越权")
    for a in document.activities:
        if (
            a.block_id in c.locked_block_hashes
            and digest(a) != c.locked_block_hashes[a.block_id]
        ):
            raise ValueError("原样锁被破坏")
    if document.sources != c.task.sources:
        raise ValueError("来源完整性错误")
    content_hash = digest(document)
    version_id = (
        "version-"
        + digest(
            {
                "run": ctx.run_id,
                "base": base.version_id if base else None,
                "hash": content_hash,
                "configuration": digest(ctx.snapshot),
            }
        )[:24]
    )
    version = LessonVersion(
        version_id=version_id,
        run_id=ctx.run_id,
        parent_version_id=base.version_id if base else None,
        content_hash=content_hash,
        constraint_version=c.version,
        brief_version=document.brief.version,
        configuration_hash=digest(ctx.snapshot),
        document=document,
    )
    ctx.store.save_version(version)
    return version


def make_spec(
    node_id: str,
    input_type: type[Model],
    output_type: type[Model],
    purpose: str,
    *,
    upstream=(),
    role="pipeline",
    model=False,
    prompt_version="0.1",
    rubric_refs=(),
) -> NodeSpec:
    return NodeSpec(
        node_id=node_id,
        spec_version="1",
        purpose=purpose,
        applicability_rule=(
            "注册量规适用时执行" if role == "review" else "新建任务进入此阶段时执行"
        ),
        required_inputs=tuple(
            k for k, v in input_type.model_fields.items() if v.is_required()
        ),
        upstream_dependencies=tuple(upstream),
        input_schema=input_type.model_json_schema(),
        output_schema=output_type.model_json_schema(),
        reads=tuple(input_type.model_fields),
        allowed_proposals=(output_type.__name__,),
        allowed_writes=("lesson_versions",) if node_id == "N41" else (),
        provider_capabilities=(
            (("structured_review",) if role == "review" else ("structured_generation",))
            if model
            else ()
        ),
        prompt_version=prompt_version if model else "program-1",
        rubric_versions=tuple(rubric_refs),
        timeout_policy="configuration.limits.node_timeout_seconds 与任务剩余时限取最小值",
        retry_policy="仅超时和适配器显式 retryable 错误，所有尝试计入同一预算",
        budget_policy="调用前原子预留；未知用量保留；停止后不派发",
        success_rule="输出 schema 校验通过；completed 不等于检查满足",
        skip_rule="仅程序证明不适用；必查缺实现记录缺失，不能跳过为成功",
        failure_rule="保存尝试及错误；不生成覆盖，不接受迟到覆盖",
        invalidation_dependencies=(
            "content",
            "constraints",
            "sources",
            "brief",
            "profile",
            "rubrics",
            "prompt",
            "policy",
            "model",
        ),
        acceptance_case_ids=(
            "normal_revision",
            "timeout",
            "version_mismatch",
            "cancel",
            "bounded_revision",
            "configuration_extensions",
        ),
        role=role,
    )


def build_nodes(
    criteria: tuple[Criterion, ...], prompt_version: str = "0.1"
) -> NodeRegistry:
    registry = NodeRegistry()

    def add(node, inp, out, fn, purpose, upstream=(), model=False, role="pipeline"):
        refs = tuple(
            f"{c.criterion_id}@{c.version}" for c in criteria if c.reviewer == node
        )
        spec = make_spec(
            node,
            inp,
            out,
            purpose,
            upstream=upstream,
            role=role,
            model=model,
            prompt_version=prompt_version,
            rubric_refs=refs,
        )
        executor = fn if hasattr(fn, "execute") else FunctionExecutor(fn)
        registry.register(spec, executor, inp, out)

    add(
        "N00",
        TaskInput,
        AcceptedInput,
        lambda v, c: AcceptedInput(task=v),
        "验证新建任务字段",
    )
    add(
        "N10",
        AcceptedInput,
        NewContext,
        lambda v, c: NewContext(task=v.task),
        "明确无原稿新建上下文",
        ("N00",),
    )
    add("N20", NewContext, Constraints, constraints, "冻结条件和授权", ("N10",))
    add("N21", PrepareInput, ContentPacket, content, "内容与来源整理", ("N20",))
    add("N22", PrepareInput, LearnerPacket, learner, "学情与学习支持整理", ("N20",))
    add(
        "N23",
        PrepareInput,
        FeasibilityPacket,
        feasibility,
        "资源时间与边界整理",
        ("N20",),
    )
    add(
        "N24",
        BundleInput,
        ContextBundle,
        lambda v, c: ContextBundle.model_validate(v.model_dump()),
        "多维准备汇合",
        ("N21", "N22", "N23"),
    )
    add(
        "N30",
        GoalInput,
        GoalSet,
        GenerateExecutor("goals", "blueprint"),
        "目标设计",
        ("N24",),
        True,
    )
    add(
        "N31",
        EvidenceInput,
        EvidencePlan,
        GenerateExecutor("evidence", "blueprint"),
        "学习证据设计",
        ("N30",),
        True,
    )
    add(
        "N32",
        BriefInput,
        DesignBrief,
        GenerateExecutor("brief", "blueprint"),
        "活动蓝图",
        ("N31",),
        True,
    )
    add(
        "N33",
        BlueprintInput,
        BlueprintVerdict,
        blueprint_check,
        "先检查蓝图再展开",
        ("N32",),
    )
    add(
        "N40",
        GenerationInput,
        ContentProposal,
        GenerateExecutor("content", "generate"),
        "生成/受限修订提案",
        ("N33",),
        True,
    )
    add("N41", ApplyInput, LessonVersion, apply_content, "唯一正文提交入口", ("N40",))
    add(
        "N42",
        ReviewInput,
        RuleResult,
        lambda v, c: RuleEvaluator().evaluate(rule_request(v, c)),
        "程序不变量校验",
        ("N41",),
    )
    add(
        "N50",
        ReviewSchedulingInput,
        WorkPlan,
        lambda v, c: ExecutionPolicy().plan(
            v.review, registry, v.review.criteria, c.snapshot, c.run_id, v.round_number
        ),
        "按注册节点和适用量规形成必查工作集合",
        ("N42",),
    )
    for node, purpose in (
        ("R2", "模拟教学一致性检查"),
        ("R4", "模拟实施与学习支持检查"),
    ):
        add(
            node,
            ReviewInput,
            ReviewResult,
            ReviewExecutor(),
            purpose,
            ("N42",),
            True,
            "review",
        )
    add(
        "N60",
        AggregateInput,
        AggregationResult,
        lambda v, c: ResultAggregator().merge(
            v.expected, v.results, v.version, v.criteria
        ),
        "核对版本、覆盖与证据",
        ("N50",),
    )
    add(
        "N70",
        RevisionInput,
        RevisionPlan,
        lambda v, c: RevisionPlanner().plan(
            v.aggregation,
            v.constraints,
            v.revision_round,
            v.max_rounds,
            tuple(sorted({x.reviewer for x in c.snapshot.criteria})),
        ),
        "受限修订与停止计划",
        ("N60",),
    )
    add(
        "N80",
        DeliveryInput,
        DeliverySnapshot,
        lambda v, c: DeliverySnapshot(
            run_id=c.run_id,
            version=v.version,
            configuration=c.snapshot,
            run_status=v.run_status,
            check_status=v.aggregation.check_status,
            model_mode=c.provider.mode,
            unresolved=unresolved(v.aggregation, v.version),
            aggregation=v.aggregation,
            changes=v.changes,
            stop_reason=v.stop_reason,
        ),
        "冻结交付快照",
        ("N60",),
    )
    return registry


def unresolved(aggregate: AggregationResult, version: LessonVersion) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            (
                *("必查缺失：" + ref for ref in aggregate.missing_criteria),
                *(f.reason for f in aggregate.findings if f.conclusion != "satisfied"),
                *version.document.assumptions,
                "模型与语义评审为模拟实现；教学规则待教师验证。",
            )
        )
    )


def changes_between(
    base: LessonVersion | None, current: LessonVersion
) -> tuple[Change, ...]:
    previous = {a.block_id: a for a in base.document.activities} if base else {}
    result = []
    for a in current.document.activities:
        before = previous.get(a.block_id)
        if before != a:
            fields = tuple(
                k
                for k, v in a.model_dump().items()
                if before is None or before.model_dump()[k] != v
            )
            result.append(
                Change(
                    block_id=a.block_id,
                    before_hash=digest(before) if before else None,
                    after_hash=digest(a),
                    changed_fields=fields,
                )
            )
    return tuple(result)
