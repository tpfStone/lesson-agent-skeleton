from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .contracts import DeliverySnapshot, canonical
from .storage import Store


def markdown(snapshot: DeliverySnapshot) -> str:
    d = snapshot.version.document
    lines = [
        f"# {d.task.topic}",
        "",
        f"> {d.simulation_notice}",
        "",
        f"版本：{snapshot.version.version_id}",
        f"正文摘要：{snapshot.version.content_hash}",
        f"配置摘要：{snapshot.version.configuration_hash}",
        f"运行：{snapshot.run_status}；检查：{snapshot.check_status}；教师：{snapshot.teacher_status}",
        f"模型：{snapshot.configuration.model_id}（{snapshot.model_mode}）",
        f"教学配置：{snapshot.configuration.profile.profile_id}@{snapshot.configuration.profile.version}",
        f"科目：{d.task.subject}；年级：{d.task.grade}；课时：{d.duration_minutes} 分钟",
        f"课时来源：{'教师输入' if d.task.duration_minutes else '试验配置默认值（待产品确认）'}",
        "",
    ]
    for section in d.sections:
        lines.extend([f"## {section}", ""])
        if section == "学习目标":
            lines.extend(f"- {g.goal_id}：{g.description}" for g in d.goals.goals)
        elif section == "学习证据":
            for e in d.evidence.items:
                lines.extend(
                    [
                        f"- {e.evidence_id} → {e.goal_id}：{e.task}",
                        f"  收集：{e.collection}",
                        f"  判断：{e.criterion}",
                        f"  后续行动：{e.feedback_action}",
                    ]
                )
        elif section == "活动安排":
            for a in d.activities:
                lines.extend(
                    [
                        f"### {a.block_id} {a.title}（{a.minutes} 分钟）",
                        "",
                        f"目标：{', '.join(a.goal_ids)}；证据：{', '.join(a.evidence_ids)}",
                        "",
                        f"教师：{a.teacher_action}",
                        "",
                        f"学生：{a.student_action}",
                        "",
                        f"提问：{a.question}",
                        "",
                        f"反馈后行动：{a.feedback_action or '尚未完成'}",
                        "",
                        f"学习支持：{a.support}",
                        "",
                    ]
                )
        elif section == "假设与复核":
            lines.extend(f"- {s}" for s in snapshot.unresolved)
        else:
            lines.append("本试验配置要求此章节；具体教学内容尚待教师补充与验证。")
        lines.append("")
    lines.extend(["## 资料", ""])
    lines.extend(
        [
            f"- {s.source_id} / {s.locator}（用户提供，未核验）：{s.text}"
            for s in d.sources
        ]
        or ["未提供正式来源。"]
    )
    lines.extend(["", "## 本轮实际字段差异", ""])
    lines.extend(
        [
            f"- {c.block_id}：{', '.join(c.changed_fields)}（字段变化不等于已证明教学问题解决）"
            for c in snapshot.changes
        ]
        or ["无正文变化。"]
    )
    lines.extend(["", f"停止原因：{snapshot.stop_reason}", ""])
    return "\n".join(lines)


class Exporter:
    renderer_version = "1"

    def __init__(self, store: Store, root: str | Path):
        self.store = store
        self.root = Path(root)

    def render(self, snapshot: DeliverySnapshot, format: str) -> str:
        return (
            snapshot.model_dump_json(indent=2)
            if format == "json"
            else markdown(snapshot)
        )

    def export(
        self, run_id: str, formats: tuple[str, ...] = ("json", "md")
    ) -> list[dict]:
        snapshot = self.store.delivery(run_id)
        for format in formats:
            if format not in {"json", "md"}:
                raise ValueError("第一阶段仅支持 json/md")
            self.store.export_status(run_id, format, "running")
            try:
                directory = self.root / run_id
                directory.mkdir(parents=True, exist_ok=True)
                path = (
                    directory
                    / f"{snapshot.version.version_id}.renderer-{self.renderer_version}.{format}"
                )
                content = self.render(snapshot, format)
                temp = path.with_suffix(path.suffix + ".tmp")
                temp.write_text(content, encoding="utf-8")
                loaded = temp.read_text(encoding="utf-8")
                if format == "json":
                    if DeliverySnapshot.model_validate_json(loaded) != snapshot:
                        raise ValueError("JSON 回读不一致")
                elif (
                    snapshot.version.version_id not in loaded
                    or snapshot.version.content_hash not in loaded
                ):
                    raise ValueError("Markdown 缺少版本绑定")
                temp.replace(path)
                actual = path.read_bytes()
                self.store.export_status(
                    run_id,
                    format,
                    "succeeded",
                    str(path.resolve()),
                    hashlib.sha256(actual).hexdigest(),
                )
            except Exception as exc:
                self.store.export_status(
                    run_id, format, "failed", error=type(exc).__name__
                )
        return self.store.exports(run_id)
