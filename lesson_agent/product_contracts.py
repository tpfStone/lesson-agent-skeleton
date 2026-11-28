"""Version 2 product contracts. Legacy v1 contracts and stored reports remain readable."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import ConfigDict, Field, model_validator
from .contracts import Model, digest


class V2(Model):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always", allow_inf_nan=False)
    schema_version: Literal["2"] = "2"


class Conditions(V2):
    subject: str = Field(min_length=1, max_length=100)
    grade: str = Field(min_length=1, max_length=100)
    topic: str = Field(min_length=1, max_length=200)
    session_minutes: tuple[int, ...] = (45,)
    learner_information: str | None = Field(default=None, max_length=8000)
    resources: tuple[str, ...] | None = None
    requirements: tuple[str, ...] = ()
    sources: tuple[dict[str, str], ...] = ()

    @model_validator(mode="after")
    def valid(self):
        if any(not v.strip() for v in (self.subject, self.grade, self.topic)):
            raise ValueError("subject/grade/topic 不能为空白")
        if not 1 <= len(self.session_minutes) <= 12 or any(type(m) is not int or not 10 <= m <= 180 for m in self.session_minutes):
            raise ValueError("session_minutes: 1–12 课时，每课时 10–180 分钟")
        if len(str(self.model_dump())) > 60000:
            raise ValueError("教学输入超过 60000 字符")
        return self


class Block(V2):
    block_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    kind: Literal["heading", "paragraph", "table", "activity"] = "activity"
    text: str = Field(default="", max_length=16000)
    rows: tuple[tuple[str, ...], ...] = ()
    session: int = Field(default=1, ge=1, le=12)
    minutes: int = Field(default=0, ge=0, le=180)
    goal_ids: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    teacher_action: str = ""
    student_task: str = ""
    question: str = ""
    expected_output: str = ""
    feedback: str = ""
    support: str = ""
    resources: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    source_locator: str | None = None


class Objective(V2):
    goal_id: str
    description: str = Field(min_length=1)
    observable_performance: str = Field(min_length=1)


class LearningEvidence(V2):
    evidence_id: str
    goal_ids: tuple[str, ...] = Field(min_length=1)
    task: str = Field(min_length=1)
    criterion: str = Field(min_length=1)
    feedback: str = Field(min_length=1)


class Blueprint(V2):
    goals: tuple[Objective, ...] = Field(min_length=1, max_length=30)
    evidence: tuple[LearningEvidence, ...] = Field(min_length=1, max_length=60)
    activities: tuple[Block, ...] = Field(min_length=1, max_length=100)
    assumptions: tuple[str, ...] = ()


class Content(V2):
    conditions: Conditions
    blueprint: Blueprint | None = None
    blocks: tuple[Block, ...] = Field(min_length=1, max_length=1000)
    assumptions: tuple[str, ...] = ()
    source_gaps: tuple[str, ...] = ()

    @model_validator(mode="after")
    def unique_blocks(self):
        if len({b.block_id for b in self.blocks}) != len(self.blocks):
            raise ValueError("重复正文 block_id")
        return self


class Protection(V2):
    kind: Literal["exact", "structure", "semantic"]
    path: str  # JSON pointer in Content, e.g. /blocks/0/text
    description: str = ""


class TaskSpec(V2):
    mode: Literal["new", "history_optimize", "upload_optimize"] = "new"
    conditions: Conditions
    base_version_id: str | None = None
    source_id: str | None = None
    intent: str = Field(default="", max_length=8000)
    allowed_paths: tuple[str, ...] = ()
    protections: tuple[Protection, ...] = ()
    restructure: bool = False
    design_change_authorized: bool = False
    design_tradeoffs: tuple[str, ...] = ()

    @model_validator(mode="after")
    def explicit_base(self):
        if len(self.design_tradeoffs)>2 or any(not x.strip() or len(x)>4000 for x in self.design_tradeoffs) or len({x.strip() for x in self.design_tradeoffs})!=len(self.design_tradeoffs):
            raise ValueError("设计取舍最多2项，必须非空、互异且每项不超过4000字符")
        if self.mode == "history_optimize" and not self.base_version_id:
            raise ValueError("history_optimize 必须明确 base_version_id")
        if self.mode == "upload_optimize" and not self.source_id:
            raise ValueError("upload_optimize 必须明确 source_id")
        if self.mode == "history_optimize" and self.source_id or self.mode == "upload_optimize" and self.base_version_id:
            raise ValueError("优化基础必须是指定历史版本或原件之一，不能混用")
        if self.mode != "new" and not self.intent.strip():
            raise ValueError("优化必须填写 intent")
        if self.mode == "new" and (self.base_version_id or self.source_id):
            raise ValueError("新建不能携带基础版本或原件")
        return self


class ProductConfig(V2):
    provider: str = "mock-a"
    profile_id: str = "generic-trial"
    profile_version: str = "2.0"
    prompt_version: str = "2.0"
    rules_version: str = "2.0"
    concurrency: int = Field(default=2, ge=1, le=4)
    retries: int = Field(default=1, ge=0, le=1)
    revision_rounds: int = Field(default=2, ge=0, le=2)
    blueprint_rounds: int = Field(default=1, ge=0, le=1)
    max_calls: int = Field(default=24, ge=1, le=100)
    max_output_tokens: int = Field(default=8000, ge=256, le=32000)
    request_timeout: float = Field(default=120, gt=0, le=600)
    active_timeout: float = Field(default=600, gt=0, le=3600)
    budgets: dict[str, float] = Field(default_factory=dict)
    single_call_experiment: bool = False
    jev_mode: Literal["off", "shadow", "enabled"] = "off"
    design_candidates: int = Field(default=1, ge=1, le=2)
    segmented_expansion: bool = False
    retrieval_enabled: bool = False

    @model_validator(mode="after")
    def finite_budgets(self):
        import math
        if any(not math.isfinite(v) or v < 0 or len(k) != 3 for k, v in self.budgets.items()):
            raise ValueError("预算需要非负有限数及三字母币种")
        return self


class Route(V2):
    path: Literal["standard", "local_patch", "complex"]
    variant: str = "standard"
    reason_codes: tuple[str, ...]
    input_fingerprint: str
    policy_version: str = "2.0"


class PatchOperation(V2):
    path: str
    before: Any
    after: Any
    reason: str = Field(min_length=1)
    issue_ids: tuple[str, ...] = ()


class PatchProposal(V2):
    base_version_id: str
    base_content_hash: str
    operations: tuple[PatchOperation, ...] = Field(min_length=1, max_length=50)


class DraftProposal(V2):
    content: Content


class SegmentProposal(V2):
    session: int = Field(ge=1,le=12)
    blocks: tuple[Block,...] = Field(min_length=1,max_length=100)


class SingleProposal(V2):
    blueprint: Blueprint
    content: Content


class ReviewItem(V2):
    rule_id: str
    dimension: Literal["R1", "R2", "R3", "R4"]
    verdict: Literal["satisfied", "unsatisfied", "undetermined", "not_applicable"]
    applicability_reason: str = Field(min_length=1)
    severity: Literal["critical", "major", "minor"] = "major"
    blocking: bool = False
    target_paths: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    reason: str = Field(min_length=1)
    suggested_action: str = ""
    required_information: tuple[str, ...] = ()


class ReviewReport(V2):
    version_id: str
    content_hash: str
    input_fingerprint: str
    items: tuple[ReviewItem, ...]
    uncovered: tuple[str, ...] = ()
    rules_version: str = "2.0"
    prompt_version: str = "2.0"
    profile_id: str = "generic-trial"
    profile_version: str = "2.0"


class SemanticVerdict(V2):
    verdict: Literal["satisfied", "unsatisfied", "undetermined"]
    reasons: tuple[str, ...]
    target_paths: tuple[str, ...] = ()


class ModelUsage(V2):
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    actual_cost: float | None = Field(default=None, ge=0)
    currency: str | None = None
    price_version: str | None = None


Operation = Literal["blueprint", "draft", "patch", "review", "blueprint_review", "targeted_validation", "decision", "single_call"]


class ModelRequest(V2):
    request_id: str
    operation: Operation
    input: dict[str, Any]
    output_schema: dict[str, Any]
    instructions: str
    profile_id: str
    profile_version: str
    prompt_version: str
    max_output_tokens: int = 8000
    timeout_seconds: float = 120
    repair_errors: tuple[str, ...] = ()


class CallPermit(V2):
    request_id: str
    provider: str
    reserved_amount: float = Field(gt=0)
    currency: str
    scope: str


class ModelResponse(V2):
    output: dict[str, Any]
    actual_model: str
    usage: ModelUsage
    latency_ms: float = 0


class ProductNodeResult(V2):
    run_id: str
    work_item_id: str
    attempt_id: str
    node_ids: tuple[str,...]
    input_fingerprint: str
    base_version_id: str | None
    constraint_version: str
    blueprint_version: str | None
    execution_status: Literal["completed","skipped","timeout","failed","cancelled"]
    payload: ModelResponse | None
    coverage: tuple[str,...] = ()
    findings: tuple[str,...] = ()
    usage: ModelUsage | None = None
    provenance: dict[str,Any] = Field(default_factory=dict)
    error_code: str | None = None
    skip_reason: str | None = None

    @model_validator(mode="after")
    def truthful(self):
        if self.execution_status=="completed" and self.payload is None:
            raise ValueError("完成节点必须有输出")
        if self.execution_status!="completed" and self.coverage:
            raise ValueError("未完成节点不能提供覆盖")
        if self.execution_status=="skipped" and not self.skip_reason:
            raise ValueError("跳过必须给出原因")
        if self.execution_status in {"timeout","failed","cancelled"} and not self.error_code:
            raise ValueError("失败必须给出错误码")
        return self


class DecisionRequestV2(V2):
    decision_id: str = "D1"
    question_version: str = "2.0"
    state: dict[str, Any]
    criteria: dict[str, str]
    input_fingerprint: str
    run_id: str | None = None
    version_id: str | None = None


class DecisionResultV2(V2):
    decision_id: str
    question_version: str
    input_fingerprint: str
    outcome: str
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None
    actual_model: str
    usage: ModelUsage = ModelUsage()
    latency_ms: float = 0
    execution_status: Literal["completed", "failed", "timeout", "skipped"] = "completed"
    fallback: str | None = None


class ParsedDocument(V2):
    source_id: str
    filename: str
    sha256: str
    blocks: tuple[Block, ...]
    losses: tuple[str, ...]
    support: dict[str, str]
    locator_map: dict[str, str]


class ProductVersion(V2):
    version_id: str
    run_id: str
    parent_version_id: str | None
    content_hash: str
    constraint_hash: str
    config_hash: str
    content: Content
    changes: tuple[PatchOperation, ...] = ()

    @model_validator(mode="after")
    def hash_matches(self):
        if digest(self.content) != self.content_hash:
            raise ValueError("content_hash 不匹配")
        return self


class ProductDelivery(V2):
    run_id: str
    version: ProductVersion
    route: Route
    run_status: str
    check_status: str
    teacher_status: str = "not_reviewed"
    model_mode: Literal["simulated", "real"]
    reports: tuple[ReviewReport, ...] = ()
    unresolved: tuple[str, ...] = ()
    stop_reason: str
    recommended_version_id: str | None = None
