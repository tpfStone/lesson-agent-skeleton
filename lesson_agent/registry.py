from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel

from .contracts import (
    Criterion,
    NodeResult,
    NodeSpec,
    Phase,
    ProfileSelector,
    PromptTemplate,
    TaskInput,
    TeachingProfile,
)


class TeachingProfileRegistry:
    def __init__(self):
        self._profiles: dict[tuple[str, str], TeachingProfile] = {}

    def register(self, profile: TeachingProfile):
        key = (profile.profile_id, profile.version)
        if key in self._profiles:
            raise ValueError("禁止覆盖已有教学配置版本")
        self._profiles[key] = profile.model_copy(deep=True)

    def resolve(self, selector: ProfileSelector) -> TeachingProfile:
        return self._profiles[(selector.profile_id, selector.version)].model_copy(
            deep=True
        )


class RubricRegistry:
    def __init__(self):
        self._criteria: dict[str, Criterion] = {}

    def register(self, criterion: Criterion):
        ref = f"{criterion.criterion_id}@{criterion.version}"
        if ref in self._criteria:
            raise ValueError("禁止覆盖已有量规版本")
        self._criteria[ref] = criterion.model_copy(deep=True)

    def resolve(
        self, profile: TeachingProfile, phase: Phase, context: TaskInput
    ) -> tuple[Criterion, ...]:
        # Both built-in profiles design explanation goals. Future goal types must
        # explicitly extend this predicate, rather than executing config code.
        return tuple(
            self._criteria[ref].model_copy(deep=True)
            for ref in profile.rubric_refs
            if phase in self._criteria[ref].phase_actions
        )


class PromptRegistry:
    def __init__(self):
        self._prompts: dict[tuple[str, str, str], PromptTemplate] = {}

    def register(self, prompt: PromptTemplate):
        key = (prompt.node_id, prompt.profile_version, prompt.version)
        if key in self._prompts:
            raise ValueError("禁止覆盖已有提示词版本")
        self._prompts[key] = prompt

    def resolve(
        self, node_id: str, profile_version: str, prompt_version: str
    ) -> PromptTemplate:
        return self._prompts[(node_id, profile_version, prompt_version)]


InputT = TypeVar("InputT", bound=BaseModel, contravariant=True)
OutputT = TypeVar("OutputT", bound=BaseModel, covariant=True)


class NodeExecutor(Protocol[InputT, OutputT]):
    async def execute(self, value: InputT, context: "ExecutionContext") -> OutputT: ...


class NodeRegistration:
    def __init__(
        self,
        spec: NodeSpec,
        input_type: type[BaseModel],
        output_type: type[BaseModel],
        executor: NodeExecutor,
    ):
        self.spec = spec
        self.input_type = input_type
        self.output_type = output_type
        self.executor = executor


class NodeRegistry:
    def __init__(self):
        self.entries: dict[str, NodeRegistration] = {}

    def register(
        self,
        spec: NodeSpec,
        executor: NodeExecutor,
        input_type: type[BaseModel],
        output_type: type[BaseModel],
    ):
        if spec.node_id in self.entries:
            raise ValueError(f"节点重复注册: {spec.node_id}")
        if (
            spec.input_schema != input_type.model_json_schema()
            or spec.output_schema != output_type.model_json_schema()
        ):
            raise ValueError("NodeSpec schema 与执行者契约不一致")
        if spec.node_id != "N41" and "lesson_versions" in spec.allowed_writes:
            raise ValueError("仅 N41 可提交教案版本")
        self.entries[spec.node_id] = NodeRegistration(
            spec, input_type, output_type, executor
        )

    def specs(self) -> tuple[NodeSpec, ...]:
        return tuple(e.spec for e in self.entries.values())


def load_catalog() -> tuple[TeachingProfileRegistry, RubricRegistry, PromptRegistry]:
    root = Path(__file__).parent / "config"
    profiles, rubrics, prompts = (
        TeachingProfileRegistry(),
        RubricRegistry(),
        PromptRegistry(),
    )
    for data in json.loads((root / "profiles.json").read_text(encoding="utf-8")):
        profiles.register(TeachingProfile.model_validate(data))
    for data in json.loads((root / "rubrics.json").read_text(encoding="utf-8")):
        rubrics.register(Criterion.model_validate(data))
    for data in json.loads((root / "prompts.json").read_text(encoding="utf-8")):
        prompts.register(PromptTemplate.model_validate(data))
    return profiles, rubrics, prompts


# Imported only by type checkers to keep the dependency graph acyclic.
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime import ExecutionContext
