"""Executable section 11.7 examples; no changes to the orchestration loop."""

from __future__ import annotations

import asyncio

from .contracts import *
from .nodes import make_spec
from .registry import load_catalog


class ExtraReviewExecutor:
    def __init__(self, delay_seconds: float = 0):
        self.delay_seconds = delay_seconds

    async def execute(self, value: ReviewInput, context) -> ReviewResult:
        await asyncio.sleep(self.delay_seconds)
        criterion = value.criteria[0]
        findings = tuple(
            Finding(
                criterion_id=criterion.criterion_id,
                criterion_version=criterion.version,
                conclusion="satisfied" if a.question.strip() else "unsatisfied",
                block_ids=(a.block_id,),
                evidence_snippets=(a.question or a.title,),
                severity=criterion.severity,
                reason="程序确认问题字段可读；未评估问题的教学质量。",
                evaluated_by="program",
            )
            for a in value.version.document.activities
        )
        return ReviewResult(
            version_id=value.version.version_id,
            content_hash=value.version.content_hash,
            findings=findings,
        )


def extension_catalog(*, rubric_update: bool = False):
    profiles, rubrics, prompts = load_catalog()
    old = profiles.resolve(ProfileSelector())
    extra = Criterion(
        criterion_id="QUESTION-PRESENT-01",
        version="0.1",
        reviewer="R5",
        theory_reference="工程完整性试验条目；不代表教学效果量规",
        applicability="always",
        required_inputs=("activities.question",),
        observable_evidence=("活动中的问题全文",),
        conclusion_standard="确认问题字段可读，不推断其教学质量。",
        severity="advisory",
        coverage_scope="all_activities",
        dependencies=("activities.question",),
        phase_actions={
            phase: "保留可定位的问题字段；质量待教师验证。"
            for phase in ("prepare", "blueprint", "generate", "review", "revise")
        },
        examples=(
            CriterionExample(
                name="正例",
                fields=("你如何依据材料解释？",),
                expected="satisfied",
                human_judgment="质量待评",
            ),
            CriterionExample(
                name="反例",
                fields=("空白问题",),
                expected="unsatisfied",
                human_judgment="质量待评",
            ),
            CriterionExample(
                name="信息不足",
                fields=("活动文本未解析",),
                expected="undetermined",
                human_judgment="补充正文",
            ),
        ),
    )
    rubrics.register(extra)
    refs = old.rubric_refs + ("QUESTION-PRESENT-01@0.1",)
    if rubric_update:
        criterion = next(
            c
            for c in rubrics.resolve(
                old, "review", TaskInput(subject="科学", grade="五", topic="解释")
            )
            if c.criterion_id == "FEEDBACK-ACTION-01"
        )
        rubrics.register(
            criterion.model_copy(
                update={
                    "version": "0.2",
                    "conclusion_standard": "反馈需关联学生下一次提交；本次更新仍为待教师验证初稿。",
                }
            )
        )
        refs = tuple(
            "FEEDBACK-ACTION-01@0.2" if ref == "FEEDBACK-ACTION-01@0.1" else ref
            for ref in refs
        )
    profiles.register(
        old.model_copy(
            update={
                "profile_id": "extended-trial",
                "rubric_refs": refs,
                "applicability": "增加 R5 的工程试验配置，不改变历史配置。",
            }
        )
    )
    return profiles, rubrics, prompts


def register_extra(delay_seconds: float = 0):
    def register(registry, criteria):
        spec = make_spec(
            "R5",
            ReviewInput,
            ReviewResult,
            "试验扩展：检查问题字段可读性",
            upstream=("N42",),
            role="review",
            rubric_refs=("QUESTION-PRESENT-01@0.1",),
        )
        registry.register(
            spec, ExtraReviewExecutor(delay_seconds), ReviewInput, ReviewResult
        )

    return register
