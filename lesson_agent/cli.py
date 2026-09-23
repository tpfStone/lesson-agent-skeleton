from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from .contracts import Configuration, Limits, ProfileSelector, TaskInput
from .evaluation import run_demonstrations
from .service import LessonService


def main():
    parser = argparse.ArgumentParser(
        description="教案 Agent 第一阶段骨架（默认模拟；教学规则待验证）"
    )
    parser.add_argument("--db", default="runtime/lesson-agent.sqlite3")
    parser.add_argument("--output", default="runtime/artifacts")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "create"):
        p = commands.add_parser(name)
        p.add_argument("--input", default="examples/minimal.json")
        p.add_argument("--provider", default="mock-a")
        p.add_argument("--profile", default="generic-trial")
        p.add_argument("--prompt-version", default="0.1")
        p.add_argument("--concurrency", type=int, default=2)
        p.add_argument("--revision-rounds", type=int, default=1)
        p.add_argument("--idempotency-key")
    for name in ("execute", "inspect", "cancel", "export"):
        commands.add_parser(name).add_argument("run_id")
    commands.add_parser("version").add_argument("version_id")
    commands.add_parser("evaluate")
    commands.add_parser("contracts")
    args = parser.parse_args()
    service = LessonService(args.db, args.output)
    try:
        if args.command in {"run", "create"}:
            task = TaskInput.model_validate_json(
                Path(args.input).read_text(encoding="utf-8-sig")
            )
            config = Configuration(
                provider=args.provider,
                profile=ProfileSelector(profile_id=args.profile),
                prompt_version=args.prompt_version,
                limits=Limits(
                    concurrency=args.concurrency, revision_rounds=args.revision_rounds
                ),
            )
            run_id = service.create(task, config, args.idempotency_key)
            if args.command == "run":
                asyncio.run(service.execute(run_id))
            result = service.summary(run_id)
        elif args.command == "execute":
            asyncio.run(service.execute(args.run_id))
            result = service.summary(args.run_id)
        elif args.command == "inspect":
            result = service.summary(args.run_id)
        elif args.command == "cancel":
            result = {
                "cancelled": service.store.cancel(args.run_id),
                "run_id": args.run_id,
            }
        elif args.command == "version":
            result = service.store.read_version(args.version_id).model_dump(mode="json")
        elif args.command == "export":
            result = service.exporter.export(args.run_id)
        elif args.command == "evaluate":
            result = asyncio.run(run_demonstrations(args.db, args.output))
        else:
            task = TaskInput(subject="科学", grade="五年级", topic="解释")
            snapshot, _, _ = service.configure(task, Configuration())
            path = Path(args.output) / "node-contracts.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    [s.model_dump(mode="json") for s in snapshot.node_specs],
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            result = {
                "node_contracts": str(path.resolve()),
                "node_count": len(snapshot.node_specs),
            }
        if isinstance(result, dict) and "usage" in result:
            result["usage"].pop("entries", None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if isinstance(result, dict) and (
            result.get("run_status") in {"failed", "stopped", "cancelled"}
            or result.get("all_passed") is False
        ):
            raise SystemExit(1)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(2, f"输入/配置错误：{exc}\n")


if __name__ == "__main__":
    main()
