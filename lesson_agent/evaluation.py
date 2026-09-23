from __future__ import annotations

import time
from pathlib import Path

from .contracts import *
from .extensions import extension_catalog, register_extra
from .service import LessonService


class EvaluationRunner:
    def __init__(self, service: LessonService):
        self.service = service

    async def run(
        self,
        cases: tuple[EvaluationCase, ...],
        configuration: Configuration | None = None,
    ) -> EvaluationReport:
        records = []
        for case in cases:
            started = time.monotonic()
            config = configuration or case.configuration
            result = await self.service.generate(case.task, config)
            row = self.service.store.read_run(result["run_id"])
            assertions = {
                "run_status": result["run_status"] == case.expected_run_status,
                "check_status": result["check_status"] == case.expected_check_status,
                "saved_versions": len(result["versions"]) >= case.minimum_versions,
                "simulation_marked": result["model_mode"] == "simulated",
                "json_and_markdown_readable": len(result["exports"]) == 2
                and all(
                    e["status"] == "succeeded" and Path(e["path"]).is_file()
                    for e in result["exports"]
                ),
            }
            records.append(
                EvaluationRecord(
                    case_id=case.case_id,
                    passed=all(assertions.values()),
                    assertions=tuple(k for k, v in assertions.items() if v),
                    run_id=result["run_id"],
                    configuration_hash=digest(row["configuration"]),
                    model_mode=result["model_mode"],
                    elapsed_ms=(time.monotonic() - started) * 1000,
                    model_calls=result["usage"]["model_calls"],
                    actual_cost=result["usage"]["actual_cost"],
                    unknown_cost_calls=result["usage"]["unknown_cost_calls"],
                    errors=tuple(k for k, v in assertions.items() if not v),
                )
            )
        return EvaluationReport(
            records=tuple(records), all_passed=all(r.passed for r in records)
        )


async def run_demonstrations(database: str | Path, output: str | Path) -> dict:
    task = TaskInput(subject="科学", grade="五年级", topic="用材料证据解释蒸发现象")
    service = LessonService(database, output)
    cases = (
        EvaluationCase(
            case_id="normal_revision_mock_a",
            task=task,
            configuration=Configuration(),
            minimum_versions=2,
        ),
        EvaluationCase(
            case_id="provider_mock_b",
            task=task,
            configuration=Configuration(provider="mock-b"),
            minimum_versions=2,
        ),
        EvaluationCase(
            case_id="science_profile",
            task=task,
            configuration=Configuration(
                profile=ProfileSelector(profile_id="science-trial")
            ),
            minimum_versions=2,
        ),
        EvaluationCase(
            case_id="serial",
            task=task,
            configuration=Configuration(limits=Limits(concurrency=1)),
            minimum_versions=2,
        ),
        EvaluationCase(
            case_id="parallel",
            task=task,
            configuration=Configuration(limits=Limits(concurrency=2)),
            minimum_versions=2,
        ),
    )
    reports = [await EvaluationRunner(service).run(cases)]
    extended = LessonService(
        database, output, catalog=extension_catalog(), extend_nodes=register_extra()
    )
    updated = LessonService(
        database,
        output,
        catalog=extension_catalog(rubric_update=True),
        extend_nodes=register_extra(),
    )
    timeout = LessonService(
        database, output, catalog=extension_catalog(), extend_nodes=register_extra(0.2)
    )
    selector = ProfileSelector(profile_id="extended-trial")
    for svc, case in (
        (
            extended,
            EvaluationCase(
                case_id="extra_reviewer",
                task=task,
                configuration=Configuration(profile=selector),
                minimum_versions=2,
            ),
        ),
        (
            updated,
            EvaluationCase(
                case_id="rubric_prompt_update",
                task=task,
                configuration=Configuration(
                    profile=selector, prompt_version="0.2", policy_version="0.2"
                ),
                minimum_versions=2,
            ),
        ),
        (
            timeout,
            EvaluationCase(
                case_id="extra_reviewer_timeout",
                task=task,
                configuration=Configuration(
                    profile=selector, limits=Limits(node_timeout_seconds=0.1)
                ),
                minimum_versions=2,
            ),
        ),
    ):
        reports.append(await EvaluationRunner(svc).run((case,)))
    records = tuple(record for report in reports for record in report.records)
    result = EvaluationReport(
        records=records, all_passed=all(r.passed for r in records)
    )
    path = Path(output) / "evaluation-report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return {
        "report": str(path.resolve()),
        "all_passed": result.all_passed,
        "cases": [
            {"case_id": r.case_id, "passed": r.passed, "run_id": r.run_id}
            for r in records
        ],
        "notice": "仅模拟工程验证；并发差异不证明真实模型提速，教学规则待教师验证。",
    }
