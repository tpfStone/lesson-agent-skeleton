"""Adversarial self-authored fixtures. Real-mode transport is always HTTP MockTransport."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import threading
import time
import httpx
import pytest
from lesson_agent.contracts import digest
from lesson_agent.product_contracts import *
from lesson_agent.product_mock import MockProductProvider
from lesson_agent.product_service import ProductService
from lesson_agent.product_rules import apply_patch_proposal
from lesson_agent.model_backends import DeepSeekProvider,ProviderSettings,PriceSchedule
from lesson_agent.storage import BudgetExceeded,RunClosed


def teaching():
    return TaskSpec(conditions=Conditions(subject="科学",grade="五",topic="仅工程合成资料"))


class BarrierProvider(MockProductProvider):
    def __init__(self):
        super().__init__()
        self.entered=0
        self.both=asyncio.Event()
        self.release=asyncio.Event()
    async def generate(self,request,permit=None):
        if request.operation=="review":
            self.entered+=1
            if self.entered==2: self.both.set()
            await self.release.wait()
        return await super().generate(request,permit)


async def test_review_concurrency_with_controlled_barrier(tmp_path):
    provider=BarrierProvider()
    service=ProductService(tmp_path/"barrier.sqlite",providers={"mock-a":provider})
    rid=service.create("a",teaching())
    run=asyncio.create_task(service.execute(rid))
    await asyncio.wait_for(provider.both.wait(),timeout=3)
    assert provider.entered==2 and not run.done()
    provider.release.set()
    await run
    assert service.store.read(rid)["status"]=="completed"


def test_budget_race_reserves_once(tmp_path):
    service=ProductService(tmp_path/"budget.sqlite")
    rid=service.create("a",teaching(),ProductConfig(budgets={"XTS":.1}))
    token=service.store.acquire(rid)
    barrier=threading.Barrier(2)
    def compete(index):
        request=ModelRequest(request_id=f"r{index}",operation="review",input={},output_schema={},instructions="",profile_id="g",profile_version="2",prompt_version="2")
        barrier.wait(timeout=3)
        try:
            service.store.reserve(rid,token,request,"offline",str(index),0,.1,"XTS","p1",{"XTS":.1})
            return "reserved"
        except BudgetExceeded: return "blocked"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(compete,[1,2]))
    assert sorted(results)==["blocked","reserved"]
    assert len(service.store.calls(rid))==1


def transport_service(tmp_path,conflict=False,regression=False):
    generator=MockProductProvider(delay=0)
    requests=[]
    async def handler(http_request):
        payload=json.loads(http_request.content)
        body=json.loads(payload["messages"][1]["content"])
        request=ModelRequest(request_id="offline-reply",instructions=payload["messages"][0]["content"],**body)
        response=await generator.generate(request)
        output=response.output
        if request.operation=="review":
            revised="优化建议" in request.input["version"]["content"]["blocks"][0]["question"]
            for item in output["items"]:
                failed=(item["rule_id"]=="R2-A02" or conflict and item["rule_id"]=="R1-C01") and not revised
                failed=failed or regression and revised and item["rule_id"]=="R4-F02"
                item.update(verdict="unsatisfied" if failed else "satisfied",blocking=failed,reason="离线脚本传输验证，无专业标签",
                            target_paths=["/blocks/0/question"],evidence_refs=["/blocks/0/question"])
                if conflict and failed:
                    item["suggested_action"]="删除此提问" if item["rule_id"]=="R1-C01" else "保留此提问并补充比较"
        requests.append(body)
        return httpx.Response(200,json={"model":"offline-http-deepseek-fixture","choices":[{"finish_reason":"stop","message":{"content":json.dumps(output,ensure_ascii=False)}}],
                                       "usage":{"prompt_tokens":100,"completion_tokens":100}})
    settings=ProviderSettings(deepseek_api_key="offline-test-only",allow_paid_tests=True,allowed_providers=("deepseek",),data_scope="self-authored offline transport",budget_amount=Decimal(100),budget_currency="XTS")
    provider=DeepSeekProvider(settings,pricing=PriceSchedule(currency="XTS",version="offline-price",input_per_million=Decimal(1),output_per_million=Decimal(1)),transport=httpx.MockTransport(handler))
    service=ProductService(tmp_path/"transport.sqlite",providers={"deepseek":provider},project_budgets={"XTS":100},paid_scope=settings.data_scope)
    return service,requests


async def test_deepseek_transport_full_revision_and_recovery(tmp_path):
    service,requests=transport_service(tmp_path)
    config=ProductConfig(provider="deepseek",budgets={"XTS":100},revision_rounds=1)
    rid=service.create("a",teaching(),config)
    await service.execute(rid)
    first=service.summary(rid,"a")
    assert first["status"]=="completed",first["reason"]
    assert len(first["versions"])==2
    assert first["usage"]["model_calls"]==7
    assert first["check_status"]=="checks_satisfied" # ONLY the scripted HTTP fixture, not real semantic validation.
    assert next(r for r in requests if r["operation"]=="patch")["input"]["findings"]
    with service.store.connect() as db:
        db.execute("DELETE FROM p_deliveries WHERE run_id=?",(rid,))
        db.execute("DELETE FROM p_exports WHERE run_id=?",(rid,))
        db.execute("UPDATE p_runs SET status='running',lease_until=?,lease_token='expired',active_started=? WHERE run_id=?",(time.time()-1,time.time()-2,rid))
    service.store.recover_expired()
    await service.execute(rid)
    after=service.summary(rid,"a")
    assert after["delivery"]["version"]["version_id"]==first["head"]
    assert after["usage"]["model_calls"]==7
    assert after["revision_count"]==1
    assert after["check_status"]=="checks_satisfied"


async def test_finalization_crash_recovers_without_model(tmp_path):
    service=ProductService(tmp_path/"finalize.sqlite")
    rid=service.create("a",teaching())
    await service.execute(rid)
    before=service.summary(rid,"a")
    with service.store.connect() as db:
        db.execute("DELETE FROM p_deliveries WHERE run_id=?",(rid,))
        db.execute("DELETE FROM p_exports WHERE run_id=?",(rid,))
    recovered=ProductService(service.store.path)
    await recovered.execute(rid)
    after=recovered.summary(rid,"a")
    assert after["delivery"]["version"]["version_id"]==before["head"]
    assert after["usage"]["model_calls"]==before["usage"]["model_calls"]
    assert len(after["exports"])==3


async def test_parent_patch_cannot_forge_identity_with_design_authorization(tmp_path):
    service=ProductService(tmp_path/"identity.sqlite")
    rid=service.create("a",teaching())
    await service.execute(rid)
    base=service.store.versions(rid)[0]
    req=TaskSpec(mode="history_optimize",base_version_id=base.version_id,conditions=base.content.conditions,intent="更新",allowed_paths=("/blocks/0",),design_change_authorized=True)
    old=base.content.blocks[0].model_dump(mode="json")
    proposal=PatchProposal(base_version_id=base.version_id,base_content_hash=base.content_hash,operations=(PatchOperation(path="/blocks/0",before=old,after={**old,"source_locator":"forged","block_id":"forged"},reason="untrusted"),))
    with pytest.raises(ValueError,match="identity_or_source"):
        apply_patch_proposal(base,req,proposal)


async def test_bounded_complex_extensions(tmp_path):
    from lesson_agent.product_extensions import SuppliedSourceRetriever
    service=ProductService(tmp_path/"extensions.sqlite",source_retriever=SuppliedSourceRetriever())
    req=TaskSpec(conditions=Conditions(subject="科学",grade="五",topic="比较",session_minutes=(40,40)),design_tradeoffs=("先独立观察","先共同示范"))
    config=ProductConfig(design_candidates=2,segmented_expansion=True,retrieval_enabled=True)
    rid=service.create("a",req,config)
    await service.execute(rid)
    summary=service.summary(rid,"a")
    assert summary["status"]=="completed",summary["reason"]
    assert len(summary["versions"])==1
    assert summary["usage"]["model_calls"]==8
    assert any(e["kind"]=="segmented_expansion" for e in summary["events"])
    assert any(e["kind"]=="design_candidates" for e in summary["events"])


async def test_active_time_limit_bounds_request(tmp_path):
    provider=MockProductProvider(delay=.5)
    service=ProductService(tmp_path/"time.sqlite",providers={"mock-a":provider})
    rid=service.create("a",teaching(),ProductConfig(active_timeout=.08,request_timeout=5,retries=0))
    started=time.monotonic()
    await service.execute(rid)
    assert time.monotonic()-started<.5
    assert service.store.read(rid)["status"] in {"stopped","failed"}
    assert len(service.store.calls(rid))==1


async def test_conflicting_opinions_use_bounded_validator(tmp_path):
    service,requests=transport_service(tmp_path,conflict=True)
    rid=service.create("a",teaching(),ProductConfig(provider="deepseek",budgets={"XTS":100}))
    await service.execute(rid)
    result=service.summary(rid,"a")
    assert result["status"]=="waiting_input",result["reason"]
    assert result["usage"]["model_calls"]==5
    assert any(r["operation"]=="targeted_validation" for r in requests)
    assert not any(r["operation"]=="patch" for r in requests)
    assert result["delivery"]["recommended_version_id"] is None
    work=next(e["payload"] for e in result["events"] if e["kind"]=="revision_opinions")
    assert work["accepted_group_count"]==1


async def test_rule_pack_replacement_no_orchestration_change(tmp_path):
    from lesson_agent.product_rules import TeachingRegistry
    registry=TeachingRegistry()
    registry.register_rules("2.1",[{**r,"version":"2.1","purpose":r["purpose"]+"（工程变体）"} for r in registry.rules["2.0"]])
    service=ProductService(tmp_path/"rule-replace.sqlite",registry=registry)
    rid=service.create("a",teaching(),ProductConfig(rules_version="2.1",profile_id="science-trial"))
    await service.execute(rid)
    result=service.summary(rid,"a")
    assert result["status"]=="completed",result["reason"]
    assert all(r["rules_version"]=="2.1" and r["profile_id"]=="science-trial" for r in result["reports"])
    with service.store.connect() as db:
        db.execute("DELETE FROM p_deliveries WHERE run_id=?",(rid,))
        db.execute("DELETE FROM p_exports WHERE run_id=?",(rid,))
    restarted=ProductService(service.store.path)
    restored=restarted.summary(rid,"a")
    assert restored["delivery"]["version"]["version_id"]==result["head"]
    assert len(restored["exports"])==3
    assert restored["usage"]["model_calls"]==result["usage"]["model_calls"]


async def test_late_settlement_after_delete_never_restores_content(tmp_path):
    service=ProductService(tmp_path/"delete-race.sqlite")
    rid=service.create("a",teaching())
    lease=service.store.acquire(rid)
    request=ModelRequest(request_id="late",operation="draft",input={},output_schema={},instructions="",profile_id="g",profile_version="2",prompt_version="2")
    service.store.reserve(rid,lease,request,"mock-a","f",0)
    service.store.cancel(rid,"a")
    service.store.delete(rid,"a")
    service.store.settle("late",ModelResponse(output={"private":"deleted content"},actual_model="mock",usage=ModelUsage(actual_cost=0)))
    assert service.store.calls(rid)[0]["response"] is None
    assert service.store.calls(rid)[0]["actual"]==0
    service.store.event(rid,"late_private_event",{"private":"deleted content"})
    assert service.store.events(rid)==[]


def test_blank_or_duplicate_design_tradeoffs_rejected():
    for values in ((""," "),("same","same")):
        with pytest.raises(ValueError):
            TaskSpec(conditions=teaching().conditions,design_tradeoffs=values)


def test_uncovered_review_never_passes():
    from lesson_agent.product_rules import aggregate_reports
    report=ReviewReport(version_id="v",content_hash="h",input_fingerprint="i",uncovered=("活动后半段",),items=(ReviewItem(rule_id="R1-C01",dimension="R1",verdict="satisfied",applicability_reason="适用",reason="片段已核对"),))
    assert aggregate_reports([report],["R1-C01"])[0]=="incomplete"


def test_overlapping_opinions_merge_transitively_without_prefix_collision():
    from lesson_agent.product_rules import opinion_groups
    def item(rule,paths):
        return ReviewItem(rule_id=rule,dimension="R1",verdict="unsatisfied",applicability_reason="适用",reason="离线矛盾样例",target_paths=paths)
    groups,deferred=opinion_groups([
        item("R1-C01",("/blocks/0/question",)),item("R1-C02",("/blocks/1/text",)),
        item("R1-C03",("/blocks/0","/blocks/1")),item("R1-C01",("/blocks/10",)),
    ])
    assert sorted(len(g) for g in groups)==[1,3] and not deferred


class SegmentBarrier(MockProductProvider):
    def __init__(self, fail_first=False):
        super().__init__(delay=0)
        self.fail_first=fail_first
        self.active=0
        self.max_active=0
        self.entered=asyncio.Event()
        self.both=asyncio.Event()
        self.release=asyncio.Event()
        self.second_cancelled=False

    async def generate(self,request,permit=None):
        if request.operation!="draft" or "segment_session" not in request.input:
            return await super().generate(request,permit)
        self.active+=1
        self.max_active=max(self.max_active,self.active)
        self.entered.set()
        if self.active==2: self.both.set()
        session=request.input["segment_session"]
        try:
            if self.fail_first and session==1:
                await self.both.wait()
                response=await super().generate(request,permit)
                response.output["session"]=2
                return response
            await self.release.wait()
            return await super().generate(request,permit)
        except asyncio.CancelledError:
            if session==2: self.second_cancelled=True
            raise
        finally:
            self.active-=1


def multi_lesson():
    return TaskSpec(conditions=teaching().conditions.model_copy(update={"session_minutes":(40,40)}))


async def test_segment_concurrency_and_prompt_contract(tmp_path):
    provider=SegmentBarrier()
    service=ProductService(tmp_path/"segment-limit.sqlite",providers={"mock-a":provider})
    rid=service.create("a",multi_lesson(),ProductConfig(segmented_expansion=True,concurrency=1))
    running=asyncio.create_task(service.execute(rid))
    await asyncio.wait_for(provider.entered.wait(),timeout=3)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(provider.both.wait(),timeout=.1)
    finally:
        provider.release.set()
        await running
    assert provider.max_active==1
    assert service.store.read(rid)["status"]=="completed"
    drafts=[r for r in provider.requests if r.operation=="draft"]
    assert len(drafts)==2
    assert all(r.output_schema["title"]=="SegmentProposal" and "SegmentProposal" in r.instructions and "输出 DraftProposal" not in r.instructions for r in drafts)


async def test_failed_segment_cancels_and_settles_sibling(tmp_path):
    provider=SegmentBarrier(fail_first=True)
    service=ProductService(tmp_path/"segment-cancel.sqlite",providers={"mock-a":provider})
    rid=service.create("a",multi_lesson(),ProductConfig(segmented_expansion=True))
    await asyncio.wait_for(service.execute(rid),timeout=3)
    assert service.store.read(rid)["status"]=="failed"
    assert provider.active==0 and provider.second_cancelled
    assert not service.store.versions(rid)
    assert all(c["state"]!="sent" for c in service.store.calls(rid))
    cancelled=[e["payload"] for e in service.store.events(rid) if e["kind"]=="node_result" and e["payload"]["execution_status"]=="cancelled"]
    assert len(cancelled)==1 and cancelled[0]["usage"]["actual_cost"]==0
    assert cancelled[0]["provenance"]["mode"]=="simulated"


async def test_retrieval_deadline_cancels_before_model_calls(tmp_path):
    class BlockingRetriever:
        cancelled=False
        async def retrieve(self,task):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled=True
                raise
    retriever=BlockingRetriever()
    service=ProductService(tmp_path/"retrieval-time.sqlite",source_retriever=retriever)
    rid=service.create("a",multi_lesson(),ProductConfig(retrieval_enabled=True,active_timeout=.1,request_timeout=5))
    await asyncio.wait_for(service.execute(rid),timeout=2)
    assert retriever.cancelled
    assert service.store.read(rid)["status"]=="stopped"
    assert not service.store.calls(rid)


async def test_retrieval_context_frozen_across_recovery(tmp_path):
    class CountingRetriever:
        calls=0
        async def retrieve(self,task):
            self.calls+=1
            return {"provider":"offline-counting","sources":[],"generation":self.calls}
    retriever=CountingRetriever()
    service=ProductService(tmp_path/"retrieval-recovery.sqlite",source_retriever=retriever)
    rid=service.create("a",multi_lesson(),ProductConfig(retrieval_enabled=True))
    await service.execute(rid)
    before=service.store.usage(rid)["model_calls"]
    with service.store.connect() as db:
        db.execute("UPDATE p_runs SET status='running',lease_token='expired',lease_until=?,active_started=? WHERE run_id=?",(time.time()-1,time.time()-2,rid))
        db.execute("DELETE FROM p_deliveries WHERE run_id=?",(rid,))
        db.execute("DELETE FROM p_exports WHERE run_id=?",(rid,))
    service.store.recover_expired()
    await service.execute(rid)
    assert retriever.calls==1
    assert service.store.usage(rid)["model_calls"]==before
    assert service.store.read(rid)["status"]=="completed"


async def test_rejected_review_cannot_claim_node_coverage(tmp_path):
    class WrongVersion(MockProductProvider):
        async def generate(self,request,permit=None):
            response=await super().generate(request,permit)
            if request.operation=="review": response.output["version_id"]="unrelated-version"
            return response
    service=ProductService(tmp_path/"coverage.sqlite",providers={"mock-a":WrongVersion(delay=0)})
    rid=service.create("a",teaching())
    await service.execute(rid)
    result=service.summary(rid,"a")
    assert not result["reports"] and result["check_status"]=="incomplete"
    assert not [e for e in result["events"] if e["kind"]=="node_result" and e["payload"]["coverage"]]


async def test_revision_records_resolved_and_regressed_rules(tmp_path):
    service,_=transport_service(tmp_path,regression=True)
    rid=service.create("a",teaching(),ProductConfig(provider="deepseek",budgets={"XTS":100},revision_rounds=1))
    await service.execute(rid)
    result=service.summary(rid,"a")
    assert result["status"]=="stopped" and result["check_status"]=="issues_found"
    verification=next(e["payload"] for e in result["events"] if e["kind"]=="revision_verification")
    assert verification["issues"]["R2-A02"]=="verified_fixed"
    assert verification["regressed"]==["R4-F02"]
    assert result["delivery"]["recommended_version_id"] is None
    assert result["usage"]["model_calls"]==7


@pytest.mark.parametrize("delete_after_cancel",[False,True])
async def test_cancel_after_send_records_result_without_committing(tmp_path,delete_after_cancel):
    class ControlledProvider(MockProductProvider):
        def __init__(self):
            super().__init__(delay=0)
            self.entered=asyncio.Event()
            self.release=asyncio.Event()
        async def generate(self,request,permit=None):
            self.entered.set()
            await self.release.wait()
            return await super().generate(request,permit)
    provider=ControlledProvider()
    service=ProductService(tmp_path/"cancel-response.sqlite",providers={"mock-a":provider})
    rid=service.create("a",teaching())
    running=asyncio.create_task(service.execute(rid))
    await asyncio.wait_for(provider.entered.wait(),timeout=3)
    service.store.cancel(rid,"a")
    if delete_after_cancel: service.store.delete(rid,"a")
    provider.release.set()
    await asyncio.wait_for(running,timeout=3)
    calls=service.store.calls(rid)
    assert len(calls)==1 and calls[0]["actual"]==0
    assert not service.store.versions(rid)
    if delete_after_cancel:
        assert service.store.events(rid)==[] and calls[0]["response"] is None
        with pytest.raises(KeyError): service.store.read(rid)
    else:
        assert service.store.read(rid)["status"]=="cancelled"
        nodes=[e["payload"] for e in service.store.events(rid) if e["kind"]=="node_result"]
        assert len(nodes)==1 and nodes[0]["execution_status"]=="cancelled"
        assert nodes[0]["attempt_id"]==calls[0]["request_id"]
        assert nodes[0]["usage"]["actual_cost"]==0 and nodes[0]["provenance"]["actual_model"]


async def test_delete_during_export_cannot_restore_any_content(tmp_path,monkeypatch):
    from lesson_agent import document_io
    service=ProductService(tmp_path/"delete-export.sqlite")
    rid=service.create("a",teaching())
    await service.execute(rid)
    delivery_id,delivery=service.store.delivery(rid)
    before=len(service.store.calls(rid))
    render=document_io.render_json
    def interleaved(snapshot):
        service.store.delete(rid,"a")
        return render(snapshot)
    monkeypatch.setattr(document_io,"render_json",interleaved)
    service.export(rid,("json",))
    with service.store.connect() as db:
        for table in ("p_runs","p_versions","p_worksets","p_reports","p_deliveries","p_exports","p_events"):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE run_id=?",(rid,)).fetchone()[0]==0
    assert len(service.store.calls(rid))==before
    assert all(c["response"] is None for c in service.store.calls(rid))
    assert service.store.export_result(delivery_id,rid,"docx",b"late-private-content") is False
    with pytest.raises(RunClosed): service.store.save_delivery(delivery)
    with pytest.raises(RunClosed): service.store.workset(rid,"late",{"private":"content"})


async def test_project_budget_cannot_exceed_explicit_supplier_authorization(tmp_path):
    service,requests=transport_service(tmp_path)
    service.project_budgets={"XTS":101}
    with pytest.raises(ValueError,match="项目预算"):
        service.create("a",teaching(),ProductConfig(provider="deepseek",budgets={"XTS":101}))
    assert not requests and not service.store.list_tasks("a")
    service.project_budgets={"XTS":100}
    rid=service.create("a",teaching(),ProductConfig(provider="deepseek",budgets={"XTS":100}))
    lease=service.store.acquire(rid)
    with service.store.connect() as db:
        db.execute("INSERT INTO p_calls(request_id,run_id,provider,fingerprint,operation,attempt,state,reserved,actual,currency,price_version,started,epoch) VALUES(?,?,?,?,?,0,'succeeded',100,100,'XTS','offline-price',?,0)",("prior-usage",rid,"deepseek","prior","review",time.time()))
    # Mutating only the runtime project limit cannot raise the explicit supplier authorization.
    service.project_budgets={"XTS":1000}
    with pytest.raises(BudgetExceeded):
        await service._call(rid,lease,ProductConfig(provider="deepseek",budgets={"XTS":1000}),"blueprint",{"task":teaching().model_dump(mode="json")},Blueprint)
    assert not requests and len(service.store.calls(rid))==1
