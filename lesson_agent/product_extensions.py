"""Bounded source extension; identity and claim support are explicitly separate."""
from typing import Protocol
from .product_contracts import TaskSpec


class SourceRetriever(Protocol):
    async def retrieve(self, task:TaskSpec) -> dict: ...


class SuppliedSourceRetriever:
    """Runnable local example. No remote search, authority inference or network access."""
    async def retrieve(self,task):
        return {"provider":"supplied-source-index/1","source_identity":"user_supplied_unverified",
                "claim_support":"not_inferred","sources":list(task.conditions.sources),
                "gaps":[] if task.conditions.sources else ["未提供可检索的本地资料"]}
