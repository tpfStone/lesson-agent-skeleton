from __future__ import annotations

from .contracts import *
from .registry import NodeRegistry


class RuleEvaluator:
    """Program invariants cannot be removed by teaching configuration."""

    def evaluate(self, request: RuleRequest) -> RuleResult:
        findings: list[Finding] = []

        def fail(criterion: str, reason: str, blocks: tuple[str, ...] = ()):
            findings.append(
                Finding(
                    criterion_id=criterion,
                    criterion_version="1",
                    conclusion="unsatisfied",
                    severity="blocking",
                    reason=reason,
                    block_ids=blocks,
                    evaluated_by="program",
                )
            )

        goals = {g.goal_id for g in request.goals.goals}
        evidence = {e.evidence_id for e in request.evidence.items}
        blocks = {a.block_id for a in request.activities}
        if (
            len(goals) != len(request.goals.goals)
            or len(evidence) != len(request.evidence.items)
            or len(blocks) != len(request.activities)
        ):
            fail("SYS-IDS", "目标、证据或活动 ID 重复")
        if (
            request.evidence.goal_version != request.goals.version
            or request.brief.goal_version != request.goals.version
            or request.brief.evidence_version != request.evidence.version
        ):
            fail("SYS-VERSION", "蓝图依赖版本不一致")
        if (
            abs(
                sum(a.minutes for a in request.activities)
                - request.constraints.duration_minutes
            )
            > request.profile.duration_tolerance
        ):
            fail("SYS-DURATION", "活动时长不满足明确课时")
        linked_goals: set[str] = set()
        for e in request.evidence.items:
            if e.goal_id not in goals:
                fail("SYS-LINKS", "学习证据引用未知目标")
            if e.performance != "explain_with_evidence":
                fail(
                    "SYS-BLUEPRINT-PERFORMANCE",
                    "模拟样例目标要求解释，证据任务只要求抄写",
                )
        seen: set[str] = set()
        for a in request.activities:
            if not set(a.goal_ids) <= goals or not set(a.evidence_ids) <= evidence:
                fail("SYS-LINKS", "活动引用未知目标或证据", (a.block_id,))
            related = {
                e.goal_id
                for e in request.evidence.items
                if e.evidence_id in a.evidence_ids
            }
            if not set(a.goal_ids) <= related:
                fail("SYS-LINKS", "活动与学习证据指向的目标不一致", (a.block_id,))
            if not set(a.depends_on) <= seen:
                fail(
                    "SYS-DEPENDENCY",
                    "活动依赖未知、循环或尚未发生的环节",
                    (a.block_id,),
                )
            seen.add(a.block_id)
            linked_goals.update(a.goal_ids)
            resources = request.constraints.task.resources
            if a.required_resources and (
                resources is None or not set(a.required_resources) <= set(resources)
            ):
                fail("SYS-RESOURCES", "所需资源未得到确认", (a.block_id,))
        if linked_goals != goals:
            fail("SYS-GOAL-COVERAGE", "存在没有活动机会的目标")
        if not set(request.profile.sections) <= set(request.sections):
            fail("SYS-SECTIONS", "缺少当前教学配置要求的章节")
        if request.sources != request.constraints.task.sources:
            fail("SYS-SOURCES", "来源内容或定位不符合教师提供的资料")
        if blocks != set(request.constraints.allowed_block_ids):
            fail("SYS-AUTH", "活动集合不符合当前授权范围")
        return RuleResult(findings=tuple(findings))


class ExecutionPolicy:
    def plan(
        self,
        value: ReviewInput,
        registry: NodeRegistry,
        criteria: tuple[Criterion, ...],
        configuration: ConfigurationSnapshot,
        run_id: str,
        round_number: int,
    ) -> WorkPlan:
        config_hash = digest(configuration)
        reviewers = sorted({c.reviewer for c in criteria})
        items = []
        for node in reviewers:
            own_criteria = tuple(c for c in criteria if c.reviewer == node)
            own_input = value.model_copy(update={"criteria": own_criteria})
            entry = registry.entries.get(node)
            binding = Binding(
                run_id=run_id,
                work_item_id=f"{run_id}:review-{round_number}:{node}",
                node_id=node,
                spec_version=entry.spec.spec_version if entry else "unimplemented",
                input_fingerprint=digest(
                    {"input": own_input.model_dump(mode="json"), "config": config_hash}
                ),
                base_version_id=value.version.version_id,
                content_hash=value.version.content_hash,
                constraint_version=value.constraints.version,
                brief_version=value.version.brief_version,
                configuration_hash=config_hash,
            )
            items.append(
                WorkItem(
                    binding=binding,
                    required=any(c.mandatory for c in own_criteria),
                    criterion_refs=tuple(
                        f"{c.criterion_id}@{c.version}" for c in own_criteria
                    ),
                    dependencies=("N42",),
                    executor_available=entry is not None
                    and entry.spec.role == "review",
                )
            )
        return WorkPlan(
            expected=ExpectedWorkSet(
                work_set_id=f"{run_id}:reviews-{round_number}", items=tuple(items)
            ),
            concurrency=configuration.configuration.limits.concurrency,
            policy_version=configuration.configuration.policy_version,
            reserved_calls_per_item=1 + configuration.configuration.limits.retries,
        )


class ResultAggregator:
    def merge(
        self,
        expected: ExpectedWorkSet,
        results: tuple[NodeResult[ReviewResult], ...],
        version: LessonVersion,
        criteria: tuple[Criterion, ...],
    ) -> AggregationResult:
        specs = {item.binding.work_item_id: item for item in expected.items}
        criterion_map = {f"{c.criterion_id}@{c.version}": c for c in criteria}
        accepted: dict[str, NodeResult[ReviewResult]] = {}
        rejected: list[str] = []
        # Final attempt per work item, never silently prefer an older success.
        attempts: dict[str, int] = {}
        for r in results:
            attempts[r.binding.work_item_id] = max(
                attempts.get(r.binding.work_item_id, 0), r.attempt_number
            )
        for result in results:
            work_id = result.binding.work_item_id
            item = specs.get(work_id)
            reason = self._invalid_reason(item, result, version, criterion_map)
            if result.attempt_number != attempts[work_id]:
                reason = "closed_attempt"
            if reason:
                rejected.append(f"{work_id}:{reason}")
                continue
            if work_id in accepted:
                if canonical(accepted[work_id]) != canonical(result):
                    rejected.append(f"{work_id}:conflicting_duplicate")
                    del accepted[work_id]
                continue
            accepted[work_id] = result
        conflicted_ids = {
            r.rsplit(":", 1)[0]
            for r in rejected
            if r.endswith(":conflicting_duplicate")
        }
        for work_id in conflicted_ids:
            accepted.pop(work_id, None)
        findings = tuple(
            f for result in accepted.values() for f in result.payload.findings
        )
        missing_work = tuple(
            i.binding.work_item_id
            for i in expected.items
            if i.required and i.binding.work_item_id not in accepted
        )
        covered = {ref for r in accepted.values() for ref in r.coverage}
        missing = tuple(
            sorted(
                {ref for i in expected.items if i.required for ref in i.criterion_refs}
                - covered
            )
        )
        labels: dict[tuple[str, tuple[str, ...]], set[str]] = {}
        for f in findings:
            labels.setdefault((f.criterion_id, f.block_ids), set()).add(f.conclusion)
        conflicts = tuple(
            k[0] + ":" + ",".join(k[1])
            for k, v in labels.items()
            if {"satisfied", "unsatisfied"} <= v
        )
        uncertain = any(
            f.conclusion == "undetermined" and f.severity == "blocking"
            for f in findings
        )
        if missing_work or missing or uncertain:
            status = "incomplete"
        elif conflicts or any(
            f.conclusion == "unsatisfied" and f.severity == "blocking" for f in findings
        ):
            status = "issues_found"
        else:
            status = "checks_satisfied"
        return AggregationResult(
            check_status=status,
            findings=findings,
            accepted_work_ids=tuple(sorted(accepted)),
            missing_work_ids=missing_work,
            missing_criteria=missing,
            rejected_results=tuple(rejected),
            conflicts=conflicts,
        )

    @staticmethod
    def _invalid_reason(item, result, version, criterion_map) -> str | None:
        if item is None:
            return "unexpected_work"
        if result.binding != item.binding:
            return "binding_mismatch"
        if result.provenance.configuration_hash != item.binding.configuration_hash:
            return "provenance_mismatch"
        if result.execution_status != "completed" or result.payload is None:
            return result.execution_status
        payload = result.payload
        if (
            payload.version_id != version.version_id
            or payload.content_hash != version.content_hash
        ):
            return "version_mismatch"
        refs = {f"{f.criterion_id}@{f.criterion_version}" for f in payload.findings}
        if refs != set(item.criterion_refs) or set(result.coverage) != refs:
            return "coverage_mismatch"
        blocks = {a.block_id: a for a in version.document.activities}
        sources = {s.source_id for s in version.document.sources}
        for ref in item.criterion_refs:
            criterion = criterion_map[ref]
            if criterion.coverage_scope == "all_activities":
                checked_blocks = {
                    b
                    for f in payload.findings
                    if f"{f.criterion_id}@{f.criterion_version}" == ref
                    for b in f.block_ids
                }
                if checked_blocks != set(blocks):
                    return "block_coverage_mismatch"
        for f in payload.findings:
            criterion = criterion_map.get(f"{f.criterion_id}@{f.criterion_version}")
            if criterion is None or f.severity != criterion.severity:
                return "criterion_policy_mismatch"
            if f.evaluated_by == "real" and result.provenance.mode != "real":
                return "simulation_mislabeled"
            if (
                not set(f.block_ids) <= blocks.keys()
                or not set(f.source_ids) <= sources
            ):
                return "invalid_locator"
            if f.conclusion != "undetermined" and (
                not f.block_ids or not f.evidence_snippets
            ):
                return "missing_evidence"
            fields = [
                s
                for bid in f.block_ids
                for s in blocks[bid].model_dump().values()
                if isinstance(s, str)
            ]
            if any(
                not snippet or not any(snippet in field for field in fields)
                for snippet in f.evidence_snippets
            ):
                return "fabricated_evidence"
        return None


class RevisionPlanner:
    def plan(
        self,
        aggregate: AggregationResult,
        constraints: Constraints,
        round_number: int,
        max_rounds: int,
        recheck_nodes: tuple[str, ...],
    ) -> RevisionPlan:
        failures = tuple(
            f
            for f in aggregate.findings
            if f.conclusion == "unsatisfied" and f.severity == "blocking"
        )
        blocks = tuple(sorted({b for f in failures for b in f.block_ids}))
        reason = None
        action = "none"
        reentry = None
        if aggregate.conflicts:
            action, reason = "needs_input", "conflicting_reviews"
        elif failures:
            if (
                not blocks
                or not set(blocks) <= set(constraints.allowed_block_ids)
                or set(blocks) & constraints.locked_block_hashes.keys()
            ):
                action, reason = "needs_input", "outside_authorization"
            elif round_number >= max_rounds:
                action, reason = "stop", "revision_limit"
            else:
                action = "revise"
                reentry = (
                    "N31"
                    if any(f.criterion_id == "ALIGN-EVIDENCE-01" for f in failures)
                    else "N40"
                )
        return RevisionPlan(
            action=action,
            allowed_block_ids=blocks,
            findings=failures,
            dependencies=("constraints", "brief", "candidate"),
            reentry_node=reentry,
            recheck_nodes=recheck_nodes,
            stop_reason=reason,
        )
