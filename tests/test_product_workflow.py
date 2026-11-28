import asyncio
import json
import sqlite3
import time
import pytest
from lesson_agent.contracts import digest,Usage
from lesson_agent.product_contracts import *
from lesson_agent.product_service import ProductService
from lesson_agent.product_mock import MockProductProvider
from lesson_agent.product_rules import *
from lesson_agent.product_store import ProductStore
from lesson_agent.storage import BudgetExceeded,RunClosed


def task(**updates):
    return TaskSpec(conditions=Conditions(subject="科学",grade="五年级",topic="水的变化"),**updates)


@pytest.fixture
def service(tmp_path):
    return ProductService(tmp_path/"product.sqlite3")


async def generate(service,config=None,owner="alice",input=None):
    rid=service.create(owner,input or task(),config or ProductConfig())
    await service.execute(rid)
    return rid,service.summary(rid,owner)


async def test_standard_four_calls_and_same_snapshot_exports(service):
    rid,summary=await generate(service)
    assert summary["status"]=="completed",summary["reason"]
    assert summary["check_status"]=="incomplete"
    assert summary["teacher_status"]=="not_reviewed"
    assert summary["usage"]["model_calls"]==4
    assert summary["route"]["path"]=="standard"
    assert {i["dimension"] for r in summary["reports"] for i in r["items"]}=={"R1","R2","R3","R4"}
    assert len([i for r in summary["reports"] for i in r["items"]])==14
    calls=service.store.calls(rid)
    reviews=[c for c in calls if c["operation"]=="review"]
    assert max(c["started"] for c in reviews)<min(c["finished"] for c in reviews)
    assert {e["format"] for e in summary["exports"] if e["status"]=="succeeded"}=={"json","md","docx"}
    raw=service.store.download(rid,"alice","json")
    assert json.loads(raw)["version"]["version_id"]==summary["delivery"]["version"]["version_id"]
    service.export(rid,("docx",))
    assert service.store.usage(rid)["model_calls"]==4


async def test_historical_explicit_fork_changes_one_field(service):
    rid,summary=await generate(service)
    v=summary["versions"][0]
    req=TaskSpec(mode="history_optimize",conditions=Conditions.model_validate(v["content"]["conditions"]),base_version_id=v["version_id"],intent="让提问更具体",allowed_paths=("/blocks/0/question",),protections=(Protection(kind="exact",path="/blocks/1"),))
    next_id,new=await generate(service,input=req)
    assert new["status"]=="completed",new["reason"]
    assert new["usage"]["model_calls"]==3
    final=new["versions"][-1]
    assert final["parent_version_id"]==v["version_id"]
    assert final["content"]["blocks"][1]==v["content"]["blocks"][1]
    assert [x["path"] for x in final["changes"]]==["/blocks/0/question"]
    assert service.store.version(v["version_id"]).model_dump(mode="json")==v


async def test_complex_multisession_semantic_check(service):
    req=TaskSpec(conditions=Conditions(subject="数学",grade="六年级",topic="比例",session_minutes=(40,35)))
    rid,summary=await generate(service,input=req)
    assert summary["status"]=="completed",summary["reason"]
    assert summary["route"]["path"]=="complex"
    assert summary["usage"]["model_calls"]==5
    assert summary["check_status"]!="checks_satisfied"
    bp=Blueprint.model_validate(summary["versions"][0]["content"]["blueprint"])
    assert not blueprint_errors(bp,req.conditions)
    assert len(bp.activities)==6


async def test_wait_resume_preserves_budget_and_invalidates_reports(service):
    _,summary=await generate(service)
    v=summary["versions"][0]
    req=TaskSpec(mode="history_optimize",base_version_id=v["version_id"],conditions=Conditions(subject="科学",grade="五年级",topic="水的变化",session_minutes=(35,)),intent="缩短课时",allowed_paths=("/blocks/0/question",))
    rid,new=await generate(service,input=req)
    assert new["status"]=="waiting_input"
    assert new["usage"]["model_calls"]==0
    service.resume(rid,"alice",req.conditions.model_dump(),allowed_paths=("/blocks","/blueprint"),design_change_authorized=True)
    await service.execute(rid)
    final=service.summary(rid,"alice")
    assert final["status"]=="completed",final["reason"]
    assert final["resume_count"]==1
    assert final["versions"][-1]["content"]["conditions"]["session_minutes"]==[35]


async def test_cancel_inflight_cannot_commit(service):
    service.providers["mock-a"].delay=.15
    rid=service.create("alice",task())
    pending=asyncio.create_task(service.execute(rid))
    await asyncio.sleep(.03)
    service.store.cancel(rid,"alice")
    await pending
    assert service.store.read(rid)["status"]=="cancelled"
    assert not service.store.versions(rid)
    assert len(service.store.calls(rid))==1
    assert service.store.calls(rid)[0]["actual"]==0


async def test_idempotency_and_owner_isolation(service):
    rid=service.create("alice",task(),key="same")
    assert service.create("alice",task(),key="same")==rid
    assert service.create("bob",task(),key="same")!=rid
    with pytest.raises(ValueError):
        service.create("alice",TaskSpec(conditions=Conditions(subject="语文",grade="六",topic="阅读")),key="same")
    await service.execute(rid)
    vid=service.store.versions(rid)[0].version_id
    with pytest.raises(KeyError): service.store.read(rid,"bob")
    with pytest.raises(KeyError): service.store.version(vid,"bob")
    with pytest.raises(KeyError): service.store.download(rid,"bob","docx")
    with pytest.raises(KeyError): service.store.cancel(rid,"bob")
    with pytest.raises(KeyError): service.store.delete(rid,"bob")


def test_fenced_recovery_and_unknown_no_resend(service):
    rid=service.create("alice",task())
    old=service.store.acquire(rid)
    with service.store.connect() as db: db.execute("UPDATE p_runs SET lease_until=? WHERE run_id=?",(time.time()-1,rid))
    assert service.store.recover_expired()==1
    fresh=service.store.acquire(rid)
    assert fresh!=old
    with pytest.raises(RunClosed): service.store.guard(rid,old)
    req=ModelRequest(request_id="r1",operation="blueprint",input={},output_schema={},instructions="",profile_id="g",profile_version="2",prompt_version="2")
    service.store.reserve(rid,fresh,req,"deepseek","fingerprint",0,.1,"USD","v1",{"USD":1}) if False else None
    service.store.reserve(rid,fresh,req,"mock-a","fingerprint",0)
    with service.store.connect() as db: db.execute("UPDATE p_runs SET lease_until=? WHERE run_id=?",(time.time()-1,rid))
    service.store.recover_expired()
    assert service.store.read(rid)["status"]=="stopped"
    assert service.store.calls(rid)[0]["state"]=="unknown"


def test_two_level_atomic_budget_and_unknown_reservations(service):
    config=ProductConfig(budgets={"USD":.15})
    rid=service.create("alice",task(),config)
    token=service.store.acquire(rid)
    def reserve(name,amount,currency="USD"):
        req=ModelRequest(request_id=name,operation="blueprint",input={},output_schema={},instructions="",profile_id="g",profile_version="2",prompt_version="2")
        service.store.reserve(rid,token,req,"deepseek",name,0,amount,currency,"price1",{"USD":.2,"CNY":5})
    reserve("r1",.1)
    with pytest.raises(BudgetExceeded): reserve("r2",.1)
    service.store.settle("r1",None,"timeout")
    with pytest.raises(BudgetExceeded): reserve("r3",.01)
    assert service.store.usage(rid)["by_currency"]["USD"]["retained_reservations"]==.1
    for value in (-1,float("nan"),float("inf")):
        with pytest.raises(ValueError): ModelUsage(actual_cost=value)
        with pytest.raises(ValueError): Usage(actual_cost=value)
        with pytest.raises(ValueError): ProductConfig(budgets={"USD":value})


async def test_patch_preconditions_protection_and_no_implicit_latest(service):
    _,s=await generate(service)
    base=ProductVersion.model_validate(s["versions"][0])
    req=TaskSpec(mode="history_optimize",conditions=base.content.conditions,base_version_id=base.version_id,intent="改问句",allowed_paths=("/blocks/0/question",),protections=(Protection(kind="exact",path="/blocks/0/question"),))
    p=PatchProposal(base_version_id=base.version_id,base_content_hash=base.content_hash,operations=(PatchOperation(path="/blocks/0/question",before=base.content.blocks[0].question,after="改动",reason="test"),))
    with pytest.raises(ValueError,match="exact_protection"):
        apply_patch_proposal(base,req,p)
    rid,res=await generate(service,input=req)
    assert res["status"]=="waiting_input"
    assert res["usage"]["model_calls"]==0
    with pytest.raises(ValueError): TaskSpec(mode="history_optimize",conditions=base.content.conditions,intent="最新稿")


async def test_single_call_same_reviews_and_profile_replace(service):
    rid,s=await generate(service,ProductConfig(single_call_experiment=True,profile_id="science-trial"))
    assert s["status"]=="completed",s["reason"]
    assert s["usage"]["model_calls"]==3
    assert len(s["reports"])==2
    assert any(e["kind"]=="single_call_experiment" for e in s["events"])
    assert service.registry.prompt(ProductConfig(profile_id="science-trial"),"blueprint")!=service.registry.prompt(ProductConfig(),"blueprint")


async def test_backup_and_delete_keep_budget_and_auth(service,tmp_path):
    rid,s=await generate(service)
    token=service.store.issue_token("alice")
    backup=service.store.backup(tmp_path/"backup.sqlite3")
    restored=ProductStore(backup)
    assert restored.authenticate(token)=="alice"
    assert restored.download(rid,"alice","docx")==service.store.download(rid,"alice","docx")
    before=len(service.store.calls(rid))
    service.store.delete(rid,"alice")
    with pytest.raises(KeyError): service.store.read(rid,"alice")
    assert len(service.store.calls(rid))==before
    assert all(r["response"] is None for r in service.store.calls(rid))


async def test_failed_export_does_not_regenerate(service,monkeypatch):
    rid,s=await generate(service)
    import lesson_agent.document_io as doc
    monkeypatch.setattr(doc,"render_docx",lambda _: (_ for _ in ()).throw(OSError("failure")))
    service.export(rid,("docx",))
    assert service.store.download(rid,"alice","json")
    assert next(e for e in service.store.exports(rid) if e["format"]=="docx")["status"]=="failed"
    assert service.store.usage(rid)["model_calls"]==4
