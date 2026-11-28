"""Local launch / identity / backup maintenance entry point."""
from __future__ import annotations
import argparse
import json
import sqlite3
from pathlib import Path
from .product_store import ProductStore
from .product_service import ProductService
from .product_mock import MockProductProvider


def configured_service(database,env_file=None,pricing_file=None):
    providers={name:MockProductProvider(name) for name in ("mock-a","mock-b")}
    budgets={}
    scope=""
    if env_file:
        from .model_backends import load_env,ProviderSettings,PriceSchedule,DeepSeekProvider
        load_env(env_file)
        settings=ProviderSettings.from_env()
        if pricing_file:
            pricing=json.loads(Path(pricing_file).read_text(encoding="utf-8-sig"))
            budgets=pricing.get("project_budgets",{})
            scope=settings.data_scope
            if "deepseek" in pricing.get("providers",{}):
                providers["deepseek"]=DeepSeekProvider(settings,pricing=PriceSchedule(**pricing["providers"]["deepseek"]))
    return ProductService(database,providers=providers,project_budgets=budgets,paid_scope=scope)


def main():
    parser=argparse.ArgumentParser(description="教案工作台，本地受控试用")
    parser.add_argument("--db",default="runtime/lesson-agent.sqlite3")
    commands=parser.add_subparsers(dest="command",required=True)
    serve=commands.add_parser("serve")
    serve.add_argument("--host",default="127.0.0.1",choices=["127.0.0.1","::1","localhost"])
    serve.add_argument("--port",type=int,default=8000)
    serve.add_argument("--env-file")
    serve.add_argument("--pricing-file")
    user=commands.add_parser("user")
    user.add_argument("name")
    backup=commands.add_parser("backup")
    backup.add_argument("target")
    restore=commands.add_parser("restore")
    restore.add_argument("source")
    check=commands.add_parser("check-config")
    check.add_argument("--env-file",required=True)
    args=parser.parse_args()
    if args.command=="check-config":
        from .model_backends import load_env,ProviderSettings
        load_env(args.env_file)
        print(json.dumps(ProviderSettings.from_env().presence(),ensure_ascii=False))
    elif args.command=="restore":
        target=Path(args.db)
        if target.exists():
            parser.error("恢复目标必须是新文件；停服后指定新的 --db")
        source=Path(args.source)
        if not source.is_file():
            parser.error("备份不存在")
        target.parent.mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(f"file:{source.resolve().as_posix()}?mode=ro",uri=True) as src:
            if src.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
                parser.error("备份完整性检查失败")
            with sqlite3.connect(target) as dst:
                src.backup(dst)
        print("已恢复到新数据库；备份包含当时资料与访问令牌，删除与令牌轮换需另行处理。")
    elif args.command=="user":
        print(ProductStore(args.db).issue_token(args.name))
    elif args.command=="backup":
        print(ProductStore(args.db).backup(args.target))
    else:
        import uvicorn
        from .web import create_app
        service=configured_service(args.db,args.env_file,args.pricing_file)
        uvicorn.run(create_app(service),host=args.host,port=args.port,access_log=False)


if __name__=="__main__":
    main()
