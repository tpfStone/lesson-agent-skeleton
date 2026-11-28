from __future__ import annotations

import hashlib
import json
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, revalidate_instances="always"
    )


def canonical(value: object) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


Text = Annotated[str, Field(min_length=1, max_length=4000)]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]+$", max_length=100)]
Phase = Literal["prepare", "blueprint", "generate", "review", "revise"]
Conclusion = Literal["satisfied", "unsatisfied", "undetermined"]
CheckStatus = Literal["not_checked", "incomplete", "issues_found", "checks_satisfied"]
RunStatus = Literal[
    "queued", "running", "waiting_input", "completed", "stopped", "failed", "cancelled"
]


class Source(Model):
    source_id: Identifier
    text: Text
    locator: Text
    status: Literal["user_supplied_unverified"] = "user_supplied_unverified"


class TaskInput(Model):
    subject: Annotated[str, Field(min_length=1, max_length=100)]
    grade: Annotated[str, Field(min_length=1, max_length=100)]
    topic: Annotated[str, Field(min_length=1, max_length=200)]
    duration_minutes: Annotated[int, Field(strict=True, ge=10, le=180)] | None = None
    learner_information: Text | None = None
    resources: tuple[Text, ...] | None = None
    requirements: tuple[Text, ...] = ()
    sources: tuple[Source, ...] = ()

    @model_validator(mode="after")
    def valid_input(self):
        if any(not s.strip() for s in (self.subject, self.grade, self.topic)):
            raise ValueError("科目、年级、课题不能仅含空白")
        if len(self.sources) > 20 or len(self.requirements) > 20:
            raise ValueError("试验版最多 20 份资料/要求")
        if len({s.source_id for s in self.sources}) != len(self.sources):
            raise ValueError("重复的来源 ID")
        return self


class ProfileSelector(Model):
    profile_id: Identifier = "generic-trial"
    version: Identifier = "0.1"


class TeachingProfile(Model):
    profile_id: Identifier
    version: Identifier
    applicability: Text
    limitations: Text
    sections: tuple[Text, ...]
    terminology: tuple[Text, ...]
    default_duration_minutes: int = Field(45, ge=10, le=180)
    duration_tolerance: int = Field(0, ge=0, le=5)
    source_policy: Literal["mark_missing_never_invent"] = "mark_missing_never_invent"
    citation_policy: Literal["supplied_locators_only"] = "supplied_locators_only"
    rubric_refs: tuple[str, ...]


class CriterionExample(Model):
    name: str
    fields: tuple[str, ...]
    expected: Conclusion | Literal["not_applicable"]
    human_judgment: str


class Criterion(Model):
    criterion_id: Identifier
    version: Identifier
    reviewer: Identifier
    theory_reference: Text
    applicability: Literal["always", "explanation_goal"]
    required_inputs: tuple[str, ...]
    observable_evidence: tuple[str, ...]
    conclusion_standard: Text
    missing_data_behavior: Literal["undetermined"] = "undetermined"
    severity: Literal["blocking", "advisory"]
    mandatory: bool = True
    coverage_scope: Literal["document", "all_activities"] = "document"
    human_validation_status: Literal["draft_pending_teacher_validation"] = (
        "draft_pending_teacher_validation"
    )
    dependencies: tuple[str, ...]
    phase_actions: dict[Phase, str]
    examples: tuple[CriterionExample, ...]

    @model_validator(mode="after")
    def complete_examples(self):
        if not {"satisfied", "unsatisfied", "undetermined"}.issubset(
            {e.expected for e in self.examples}
        ):
            raise ValueError("量规必须有正例、反例、信息不足样例")
        if set(self.phase_actions) != {
            "prepare",
            "blueprint",
            "generate",
            "review",
            "revise",
        }:
            raise ValueError("量规必须覆盖五个阶段")
        return self


class PromptTemplate(Model):
    node_id: str
    profile_version: str
    version: str
    instructions: Text


class Limits(Model):
    concurrency: int = Field(2, ge=1, le=8)
    retries: int = Field(1, ge=0, le=3)
    revision_rounds: int = Field(1, ge=0, le=3)
    blueprint_rounds: int = Field(1, ge=0, le=3)
    node_timeout_seconds: float = Field(2.0, gt=0, le=60)
    task_timeout_seconds: float = Field(30.0, gt=0, le=300)
    max_model_calls: int = Field(40, ge=1, le=200)
    cost_limit: float = Field(1.0, ge=0)


class Configuration(Model):
    provider: str = "mock-a"
    profile: ProfileSelector = ProfileSelector()
    prompt_version: str = "0.1"
    policy_version: str = "0.1"
    decision_provider: Literal["disabled", "mock-unknown", "mock-timeout"] = "disabled"
    limits: Limits = Limits()


class ConfigurationSnapshot(Model):
    configuration: Configuration
    profile: TeachingProfile
    criteria: tuple[Criterion, ...]
    prompts: tuple[PromptTemplate, ...]
    node_specs: tuple["NodeSpec", ...]
    model_id: str
    model_mode: Literal["simulated", "real", "unconfigured"]


class Constraints(Model):
    version: str
    task: TaskInput
    duration_minutes: int
    duration_source: Literal["teacher", "trial_profile_default"]
    allowed_block_ids: tuple[str, ...]
    locked_block_hashes: dict[str, str] = Field(default_factory=dict)
    authorization_source: Literal["new_lesson_request"] = "new_lesson_request"


class ContentPacket(Model):
    concepts: tuple[str, ...]
    sources: tuple[Source, ...]
    gaps: tuple[str, ...]
    claims_status: Literal["unverified_trial_material"] = "unverified_trial_material"


class LearnerPacket(Model):
    known: tuple[str, ...]
    prerequisites: tuple[str, ...]
    support_suggestions: tuple[str, ...]
    assumptions: tuple[str, ...]


class FeasibilityPacket(Model):
    duration_minutes: int
    resources: tuple[str, ...] | None
    allowed_block_ids: tuple[str, ...]
    unknowns: tuple[str, ...]


class ContextBundle(Model):
    constraints: Constraints
    content: ContentPacket
    learner: LearnerPacket
    feasibility: FeasibilityPacket


class Goal(Model):
    goal_id: str
    description: Text
    performance: Literal["explain_with_evidence"]
    basis: Literal["model_suggestion_pending_validation"] = (
        "model_suggestion_pending_validation"
    )
    adjustable: bool = True


class GoalSet(Model):
    version: str
    goals: tuple[Goal, ...] = Field(min_length=1)


class Evidence(Model):
    evidence_id: str
    goal_id: str
    task: Text
    collection: Text
    criterion: Text
    feedback_action: Text
    performance: Literal["explain_with_evidence", "copy_conclusion"]


class EvidencePlan(Model):
    version: str
    goal_version: str
    items: tuple[Evidence, ...] = Field(min_length=1)


class Activity(Model):
    block_id: str
    title: Text
    minutes: int = Field(ge=1, le=180)
    goal_ids: tuple[str, ...] = Field(min_length=1)
    evidence_ids: tuple[str, ...] = Field(min_length=1)
    teacher_action: Text
    student_action: Text
    question: Text
    performance: Literal["explain_with_evidence", "copy_conclusion"]
    feedback_action: str
    support: Text
    required_resources: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()


class DesignBrief(Model):
    version: str
    goal_version: str
    evidence_version: str
    activities: tuple[Activity, ...] = Field(min_length=1)
    allowed_block_ids: tuple[str, ...]


class Finding(Model):
    criterion_id: str
    criterion_version: str
    conclusion: Conclusion
    block_ids: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    evidence_snippets: tuple[str, ...] = ()
    severity: Literal["blocking", "advisory"]
    reason: Text
    suggested_change: str | None = None
    missing_information: tuple[str, ...] = ()
    evaluated_by: Literal["program", "simulated", "real"]


class RuleResult(Model):
    findings: tuple[Finding, ...]


class BlueprintVerdict(Model):
    status: Literal["ready", "revise", "needs_input", "incomplete"]
    findings: tuple[Finding, ...]


class LessonDocument(Model):
    task: TaskInput
    duration_minutes: int
    sections: tuple[str, ...]
    goals: GoalSet
    evidence: EvidencePlan
    brief: DesignBrief
    activities: tuple[Activity, ...]
    sources: tuple[Source, ...]
    assumptions: tuple[str, ...]
    simulation_notice: Literal["模拟生成；教学规则待教师验证，不代表真实教学效果"] = (
        "模拟生成；教学规则待教师验证，不代表真实教学效果"
    )


class LessonVersion(Model):
    version_id: str
    run_id: str
    parent_version_id: str | None
    content_hash: str
    constraint_version: str
    brief_version: str
    configuration_hash: str
    document: LessonDocument

    @model_validator(mode="after")
    def correct_hash(self):
        if digest(self.document) != self.content_hash:
            raise ValueError("正文摘要不匹配")
        return self


class Patch(Model):
    block_id: str
    replacement: Activity


class ContentProposal(Model):
    base_version_id: str | None
    base_content_hash: str | None
    new_document: LessonDocument | None = None
    patches: tuple[Patch, ...] = ()


class Usage(Model):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always", allow_inf_nan=False)
    model_calls: int = Field(0, ge=0)
    input_tokens: int | None = Field(None, ge=0)
    output_tokens: int | None = Field(None, ge=0)
    actual_cost: float | None = Field(None, ge=0)
    reserved_cost: float = Field(0, ge=0)
    billing_status: Literal["not_applicable", "known", "unknown"] = "not_applicable"


class Provenance(Model):
    provider: str
    model_version: str
    mode: Literal["program", "simulated", "real", "unconfigured"]
    prompt_version: str
    rubric_versions: tuple[str, ...]
    configuration_hash: str


class Binding(Model):
    run_id: str
    work_item_id: str
    node_id: str
    spec_version: str
    input_fingerprint: str
    base_version_id: str | None
    content_hash: str | None
    constraint_version: str | None
    brief_version: str | None
    configuration_hash: str


T = TypeVar("T", bound=BaseModel)


class NodeResult(Model, Generic[T]):
    binding: Binding
    attempt_id: str
    attempt_number: int
    execution_status: Literal["completed", "skipped", "timeout", "failed", "cancelled"]
    payload: T | None
    coverage: tuple[str, ...]
    issues: tuple[str, ...]
    usage: Usage
    provenance: Provenance
    elapsed_ms: float
    skip_reason: str | None = None
    error_code: str | None = None

    @model_validator(mode="after")
    def honest_status(self):
        if self.execution_status == "completed" and self.payload is None:
            raise ValueError("完成节点必须有类型化输出")
        if self.execution_status == "skipped" and not self.skip_reason:
            raise ValueError("跳过必须有原因")
        if (
            self.execution_status in {"timeout", "failed", "cancelled"}
            and not self.error_code
        ):
            raise ValueError("异常必须有错误码")
        if self.execution_status != "completed" and self.coverage:
            raise ValueError("非完成节点不能提供检查覆盖")
        return self


class NodeSpec(Model):
    node_id: str
    spec_version: str
    purpose: str
    applicability_rule: str
    required_inputs: tuple[str, ...]
    upstream_dependencies: tuple[str, ...]
    input_schema: dict
    output_schema: dict
    reads: tuple[str, ...]
    allowed_proposals: tuple[str, ...]
    allowed_writes: tuple[str, ...]
    provider_capabilities: tuple[str, ...]
    prompt_version: str
    rubric_versions: tuple[str, ...]
    timeout_policy: str
    retry_policy: str
    budget_policy: str
    success_rule: str
    skip_rule: str
    failure_rule: str
    invalidation_dependencies: tuple[str, ...]
    acceptance_case_ids: tuple[str, ...]
    role: Literal["pipeline", "review"] = "pipeline"


class WorkItem(Model):
    binding: Binding
    required: bool
    criterion_refs: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    executor_available: bool = True
    applicability_reason: str = "applicable"


class ExpectedWorkSet(Model):
    work_set_id: str
    items: tuple[WorkItem, ...]


class WorkPlan(Model):
    expected: ExpectedWorkSet
    concurrency: int
    policy_version: str
    reserved_calls_per_item: int


class ReviewResult(Model):
    version_id: str
    content_hash: str
    findings: tuple[Finding, ...]


class AggregationResult(Model):
    check_status: CheckStatus
    findings: tuple[Finding, ...]
    accepted_work_ids: tuple[str, ...]
    missing_work_ids: tuple[str, ...]
    missing_criteria: tuple[str, ...]
    rejected_results: tuple[str, ...]
    conflicts: tuple[str, ...]


class RevisionPlan(Model):
    action: Literal["revise", "stop", "needs_input", "none"]
    allowed_block_ids: tuple[str, ...]
    findings: tuple[Finding, ...]
    dependencies: tuple[str, ...]
    reentry_node: str | None
    recheck_nodes: tuple[str, ...]
    stop_reason: str | None


class Change(Model):
    block_id: str
    before_hash: str | None
    after_hash: str
    changed_fields: tuple[str, ...]


class DeliverySnapshot(Model):
    run_id: str
    version: LessonVersion
    configuration: ConfigurationSnapshot
    run_status: RunStatus
    check_status: CheckStatus
    teacher_status: Literal["not_reviewed"] = "not_reviewed"
    model_mode: Literal["simulated", "real"]
    unresolved: tuple[str, ...]
    aggregation: AggregationResult
    changes: tuple[Change, ...]
    stop_reason: str


# Each node has a concrete payload schema. Models never receive a database handle.
class AcceptedInput(Model):
    task: TaskInput


class NewContext(Model):
    task: TaskInput
    mode: Literal["new"] = "new"
    import_notice: Literal["新建任务，无原稿导入"] = "新建任务，无原稿导入"


class PrepareInput(Model):
    constraints: Constraints


class BundleInput(Model):
    constraints: Constraints
    content: ContentPacket
    learner: LearnerPacket
    feasibility: FeasibilityPacket


class GoalInput(Model):
    context: ContextBundle
    blueprint_round: int = 0


class EvidenceInput(GoalInput):
    goals: GoalSet


class BriefInput(EvidenceInput):
    evidence: EvidencePlan


class BlueprintInput(BriefInput):
    brief: DesignBrief


class GenerationInput(BlueprintInput):
    base: LessonVersion | None = None
    revision: RevisionPlan | None = None


class ApplyInput(Model):
    constraints: Constraints
    proposal: ContentProposal
    base: LessonVersion | None
    authorized_block_ids: tuple[str, ...]
    goals: GoalSet
    evidence: EvidencePlan
    brief: DesignBrief


class ReviewInput(Model):
    version: LessonVersion
    constraints: Constraints
    criteria: tuple[Criterion, ...]


class ReviewSchedulingInput(Model):
    review: ReviewInput
    round_number: int = Field(ge=0)


class AggregateInput(Model):
    expected: ExpectedWorkSet
    results: tuple[NodeResult[ReviewResult], ...]
    version: LessonVersion
    criteria: tuple[Criterion, ...]


class RevisionInput(Model):
    aggregation: AggregationResult
    constraints: Constraints
    revision_round: int
    max_rounds: int


class DeliveryInput(Model):
    version: LessonVersion
    aggregation: AggregationResult
    run_status: RunStatus
    stop_reason: str
    changes: tuple[Change, ...]


class ProviderError(Model):
    code: str
    retryable: bool
    message: str


class CallContract(Model):
    schema_version: Literal["1"] = "1"
    required_capabilities: tuple[str, ...]
    deadline_unix_ms: int
    max_output_tokens: int = Field(4000, ge=1)
    max_cost: float = Field(0, ge=0)
    prompt: PromptTemplate
    profile: TeachingProfile
    criteria: tuple[Criterion, ...]


class GenerationRequest(CallContract):
    operation: Literal["goals", "evidence", "brief", "content"]
    input: GoalInput | EvidenceInput | BriefInput | GenerationInput


class StructuredGeneration(Model):
    output: GoalSet | EvidencePlan | DesignBrief | ContentProposal | None
    usage: Usage
    error: ProviderError | None = None


class ReviewRequest(CallContract):
    input: ReviewInput


class StructuredReview(Model):
    output: ReviewResult | None
    usage: Usage
    error: ProviderError | None = None


class DecisionRequest(Model):
    question_id: str
    question_version: str
    input_fingerprint: str
    state: TaskInput
    allowed_actions: tuple[Literal["hint_only"], ...] = ("hint_only",)
    deadline_unix_ms: int
    max_cost: float = 0


class DecisionBatch(Model):
    question_id: str
    question_version: str
    input_fingerprint: str
    value: Literal["hint", "unknown"]
    action: Literal["hint_only", "fallback"]
    reason: str
    provider: str
    mode: Literal["simulated", "unconfigured"]
    usage: Usage


class RuleRequest(Model):
    phase: Literal["blueprint", "review"]
    constraints: Constraints
    profile: TeachingProfile
    goals: GoalSet
    evidence: EvidencePlan
    brief: DesignBrief
    activities: tuple[Activity, ...]
    sections: tuple[str, ...]
    sources: tuple[Source, ...]


class EvaluationCase(Model):
    case_id: str
    task: TaskInput
    configuration: Configuration
    expected_run_status: RunStatus = "completed"
    expected_check_status: CheckStatus = "incomplete"
    minimum_versions: int = 1
    acceptable_output: str = "满足结构、版本、覆盖及停止条件；无唯一教案范文"
    human_review_required: tuple[str, ...] = ("知识正确性", "教学对齐", "学情适切性")


class EvaluationRecord(Model):
    case_id: str
    passed: bool
    assertions: tuple[str, ...]
    run_id: str
    configuration_hash: str
    model_mode: str
    elapsed_ms: float
    model_calls: int
    actual_cost: float
    unknown_cost_calls: int
    errors: tuple[str, ...]


class EvaluationReport(Model):
    scope: Literal["simulated_engineering_only"] = "simulated_engineering_only"
    records: tuple[EvaluationRecord, ...]
    all_passed: bool
