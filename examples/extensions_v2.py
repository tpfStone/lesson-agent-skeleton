"""Runnable offline extension example: bounded candidates, session segments, supplied sources."""
import asyncio
from lesson_agent.product_contracts import Conditions,TaskSpec,ProductConfig
from lesson_agent.product_extensions import SuppliedSourceRetriever
from lesson_agent.product_service import ProductService


async def main():
    service=ProductService("runtime/extensions-v2.sqlite3",source_retriever=SuppliedSourceRetriever())
    task=TaskSpec(conditions=Conditions(subject="科学",grade="五年级",topic="证据与解释",session_minutes=(40,40)),
        design_tradeoffs=("先个人记录再讨论比较", "先共同观察再独立解释"))
    config=ProductConfig(design_candidates=2,segmented_expansion=True,retrieval_enabled=True)
    run=service.create("local-example",task,config)
    await service.execute(run)
    print({k:v for k,v in service.summary(run,"local-example").items() if k in {"run_id","status","check_status","reason"}})


if __name__=="__main__": asyncio.run(main())
