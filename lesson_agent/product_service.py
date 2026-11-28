"""One execution graph for standard generation, local patches and complex lessons."""
from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from .contracts import digest
from .product_contracts import *
from .product_store import ProductStore, ident
from .product_rules import *
from .product_mock import MockProductProvider
from .product_nodes import ProductNodeRegistry
from .storage import BudgetExceeded, RunClosed


class NeedsInput(Exception):
    pass


class ProductService:
    def __init__(self, database="runtime/lesson-agent.sqlite3", *, providers=None, registry=None, project_budgets=None, paid_scope="", source_retriever=None):
        self.store=ProductStore(database)
        self.registry=registry or TeachingRegistry()
        self.nodes=ProductNodeRegistry()
        self.providers=providers or {name:MockProductProvider(name) for name in ("mock-a","mock-b")}
        self.project_budgets=ProductConfig(budgets=project_budgets or {}).budgets
        self.paid_scope=paid_scope
        self.source_retriever=source_retriever
        self.policy=ExecutionPolicyV2()
        self._tasks={}
        self._provider_semaphore=asyncio.Semaphore(2)

    def _base(self, task, owner):
        if task.base_version_id:
            return self.store.version(task.base_version_id,owner).content
        if task.source_id:
            parsed=self.store.upload(task.source_id,owner)
            return Content(conditions=task.conditions,blocks=parsed.blocks,source_gaps=parsed.losses+("导入稿没有结构化目标、证据或时间安排；未补写原文",))
        return None

    def create(self, owner, task: TaskSpec, config: ProductConfig=ProductConfig(), key=None):
        task=TaskSpec.model_validate(task)
        config=ProductConfig.model_validate(config)
        self.registry.resolve(config)
        if config.provider not in self.providers:
            raise ValueError("模型后端未配置")
        if config.jev_mode!="off":
            raise ValueError("Jev 仅支持隔离实验；尚无主流程启用证据，请保持 off")
        if config.design_candidates>1 and len(task.design_tradeoffs)<config.design_candidates:
            raise ValueError("候选设计需要明确实质设计取舍 design_tradeoffs")
        if config.retrieval_enabled and self.source_retriever is None:
            raise ValueError("资料检索扩展未配置，不能声称已检索")
        provider=self.providers[config.provider]
        if provider.mode=="real" and (not self.paid_scope or not self.project_budgets or not config.budgets):
            raise ValueError("真实调用缺供应商资料范围或任务/项目预算授权")
        settings=getattr(provider,"settings",None)
        if provider.mode=="real" and settings is not None:
            if not settings.allow_paid_tests or provider.name not in settings.allowed_providers or not settings.data_scope or settings.budget_amount<=0:
                raise ValueError("真实后端未获得收费测试授权")
            if not getattr(provider,"pricing",None) or not settings.deepseek_api_key or not settings.deepseek_model:
                raise ValueError("真实后端缺少凭据、模型或版本化价格")
            currency=provider.pricing.currency
            if currency!=settings.budget_currency or not 0<self.project_budgets.get(currency,0)<=float(settings.budget_amount):
                raise ValueError("项目预算缺失或超过供应商明确授权的金额与币种")
            if self.paid_scope!=settings.data_scope:
                raise ValueError("项目资料范围与供应商授权不一致")
        base=self._base(task,owner)
        route=self.policy.route(task,config,base)
        run_id=self.store.create(owner,task,config,route,key or ident("request"))
        if not any(e["kind"]=="configuration_frozen" for e in self.store.events(run_id)):
            self.store.event(run_id,"configuration_frozen",self.configuration_snapshot(config))
        return run_id

    def configuration_snapshot(self,config):
        profile,rules=self.registry.resolve(config)
        return {"schema_version":"2","config":config.model_dump(mode="json"),"profile":profile,"rules":rules,
                "prompts":{operation:self.registry.prompt(config,operation) for operation in ("blueprint","draft","segment","patch","review","blueprint_review","single_call","targeted_validation")},
                "provider_model":self.providers[config.provider].model_id,
                "provider_mode":self.providers[config.provider].mode,
                "node_specs":[s.model_dump(mode="json") for s in self.nodes.specs()]}

    def upload(self, owner, data, filename):
        from .document_io import DocxAdapter
        parsed=DocxAdapter().parse(data,filename,ident("source"))
        self.store.save_upload(owner,data,parsed)
        return parsed

    def resume(self, run_id, owner, conditions, **updates):
        row=self.store.read(run_id,owner)
        task=TaskSpec.model_validate(row["task"])
        value=task.model_dump()
        value.update(updates)
        value["conditions"]=conditions
        new=TaskSpec.model_validate(value)
        config=ProductConfig.model_validate(row["config"])
        route=self.policy.route(new,config,self._base(new,owner))
        self.store.resume(run_id,owner,new,route)

    async def _heartbeat(self, run_id, token):
        while True:
            await asyncio.sleep(3)
            try:
                self.store.heartbeat(run_id,token)
            except (RunClosed,BudgetExceeded):
                return

    async def _call(self, run_id, token, config, operation, value, schema):
        async with self._provider_semaphore:
            return await self._call_reserved(run_id,token,config,operation,value,schema)

    async def _call_reserved(self, run_id, token, config, operation, value, schema):
        provider=self.providers[config.provider]
        profile,rules=self.registry.resolve(config)
        prompt=self.registry.prompt(config,"segment" if operation=="draft" and value.get("segment_session") else operation)
        fingerprint=digest({"operation":operation,"input":value,"schema":schema.model_json_schema(),"profile":profile,"rules":rules,"prompt":prompt,"provider":provider.model_id})
        cached=self.store.cached(run_id,fingerprint)
        if cached:
            self.store.guard(run_id,token)
            self.store.event(run_id,"saved_result_reused",{"operation":operation,"fingerprint":fingerprint})
            return schema.model_validate(cached.output)
        errors=()
        for attempt in range(config.retries+1):
            self.store.guard(run_id,token)
            request=ModelRequest(request_id=ident("request"),operation=operation,input=value,output_schema=schema.model_json_schema(),instructions=prompt,
                profile_id=config.profile_id,profile_version=config.profile_version,prompt_version=config.prompt_version,
                max_output_tokens=config.max_output_tokens,timeout_seconds=config.request_timeout,repair_errors=errors)
            reserved,currency,price_version=provider.estimate(request)
            project_limits=dict(self.project_budgets)
            settings=getattr(provider,"settings",None)
            if provider.mode=="real" and settings is not None and currency:
                project_limits[currency]=min(project_limits.get(currency,0),float(settings.budget_amount)) if currency==settings.budget_currency else 0
            self.store.reserve(run_id,token,request,provider.name,fingerprint,attempt,reserved,currency,price_version,project_limits)
            permit=CallPermit(request_id=request.request_id,provider=provider.name,reserved_amount=reserved,currency=currency,scope=self.paid_scope) if provider.mode=="real" else None
            started=time.monotonic()
            response=None
            version_value=value.get("version") or value.get("base") or {}
            node_ids=(value["work_item_id"],) if operation=="review" else self.nodes.coverage(operation)
            def node_result(status,payload=None,code=None,usage=None):
                self.store.event(run_id,"node_result",ProductNodeResult(run_id=run_id,work_item_id=value.get("work_item_id",operation)+":"+fingerprint,
                    attempt_id=request.request_id,node_ids=node_ids,input_fingerprint=fingerprint,base_version_id=version_value.get("version_id"),
                    constraint_version=digest(value.get("task",{})),blueprint_version=digest(value["blueprint"]) if "blueprint" in value else None,
                    execution_status=status,payload=payload,coverage=(),usage=usage,error_code=code,
                    provenance={"provider":provider.name,"actual_model":response.actual_model if response else None,"mode":provider.mode,
                        "prompt_hash":digest(prompt),"rules_version":config.rules_version,"profile_id":config.profile_id,"profile_version":config.profile_version}))
            try:
                current=self.store.read(run_id)
                remaining=config.active_timeout-current["active_seconds"]-max(0,time.time()-(current["active_started"] or time.time()))
                response=await asyncio.wait_for(provider.generate(request,permit),timeout=max(.001,min(config.request_timeout,remaining)))
                response=ModelResponse.model_validate(response)
                result=schema.model_validate(response.output)
                self.store.settle(request.request_id,response)
                self.store.guard(run_id,token)
                self.store.event(run_id,"model_result",{"request_id":request.request_id,"operation":operation,"fingerprint":fingerprint,"actual_model":response.actual_model,
                    "mode":provider.mode,"prompt_hash":digest(prompt),"profile_id":config.profile_id,"profile_version":config.profile_version,"rules_version":config.rules_version,"elapsed_ms":(time.monotonic()-started)*1000})
                node_result("completed",payload=response,usage=response.usage)
                return result
            except RunClosed:
                node_result("cancelled",code="run_closed",usage=response.usage if response else None)
                raise
            except BudgetExceeded:
                node_result("failed",code="budget_exceeded",usage=response.usage if response else None)
                raise
            except asyncio.CancelledError:
                usage=ModelUsage(actual_cost=0) if provider.mode=="simulated" else None
                self.store.settle(request.request_id,None,"cancelled_unknown_usage",usage)
                node_result("cancelled",code="cancelled_unknown_usage",usage=usage)
                raise
            except Exception as exc:
                code=getattr(exc,"code", "timeout" if isinstance(exc,TimeoutError) else "invalid_structure")
                usage=response.usage if response else getattr(exc,"usage",None)
                if provider.mode=="simulated" and usage is None:
                    usage=ModelUsage(actual_cost=0)
                self.store.settle(request.request_id,None,code,usage)
                node_result("timeout" if isinstance(exc,TimeoutError) else "failed",code=code,usage=usage)
                self.store.event(run_id,"model_error",{"request_id":request.request_id,"code":code,"operation":operation,"attempt":attempt})
                retryable=getattr(exc,"retryable", isinstance(exc,(ValueError,TimeoutError)))
                if not retryable or attempt>=config.retries or (provider.mode=="real" and (usage is None or usage.actual_cost is None)):
                    raise RuntimeError(code) from None
                # Schema paths only, never include response body/secrets in repair feedback.
                errors=(code,"返回内容未通过 schema 校验；核对必要字段、类型及有限值",)
                await asyncio.sleep(.01 if provider.mode=="simulated" else min(2**attempt,2))
        raise RuntimeError("retry_exhausted")

    async def _blueprint(self, run_id, token, task, config, context, feedback=(), semantic=False):
        for attempt in range(config.blueprint_rounds+1):
            bp=await self._call(run_id,token,config,"blueprint",{"task":task.model_dump(mode="json"),"context":context,"feedback":list(feedback)},Blueprint)
            errors=blueprint_errors(bp,task.conditions)
            if not errors:
                if semantic:
                    verdict=await self._call(run_id,token,config,"blueprint_review",{"task":task.model_dump(mode="json"),"blueprint":bp.model_dump(mode="json"),"context":context},SemanticVerdict)
                    self.store.event(run_id,"blueprint_semantic",verdict)
                    if verdict.verdict=="unsatisfied":
                        errors=list(verdict.reasons)
                    elif verdict.verdict=="undetermined" and self.providers[config.provider].mode=="real":
                        raise NeedsInput("blueprint_semantic_undetermined:"+";".join(verdict.reasons))
                if not errors:
                    return bp
            if attempt>=config.blueprint_rounds:
                raise RuntimeError("blueprint_invalid:"+";".join(errors))
            self.store.consume_revision(run_id,token,"blueprint:"+digest({"task":task.model_dump(),"feedback":feedback,"attempt":attempt}))
            feedback=tuple(errors)
        raise RuntimeError("blueprint_limit")

    async def _review(self, run_id, token, task, config, version):
        _,rules=self.registry.resolve(config)
        input_fingerprint=digest({"task":task.model_dump(),"version":version.model_dump(),"rules":rules,"prompt_version":config.prompt_version,"profile_id":config.profile_id,"profile_version":config.profile_version})
        groups={"N50-A":tuple(r for r in rules if r["dimension"] in {"R1","R3"}),"N50-B":tuple(r for r in rules if r["dimension"] in {"R2","R4"})}
        work_id=version.version_id+":"+input_fingerprint
        expected={"schema_version":"2","input_fingerprint":input_fingerprint,"base_version_id":version.version_id,"constraint_hash":digest(task),
                  "blueprint_hash":digest(version.content.blueprint),"rules_version":config.rules_version,
                  "work_items":[{"id":name,"required":True,"rule_ids":[r["rule_id"] for r in rs]} for name,rs in groups.items()]}
        self.store.workset(run_id,work_id,expected)
        sem=asyncio.Semaphore(config.concurrency)
        async def one(name, assigned):
            async with sem:
                started=time.time()
                report=await self._call(run_id,token,config,"review",{"version":version.model_dump(mode="json"),"task":task.model_dump(mode="json"),"rules":assigned,
                    "input_fingerprint":input_fingerprint,"work_item_id":name},ReviewReport)
                validate_report(report,version,input_fingerprint,[r["rule_id"] for r in assigned])
                report=report.model_copy(update={"rules_version":config.rules_version,"prompt_version":config.prompt_version,"profile_id":config.profile_id,"profile_version":config.profile_version})
                # Unknown input cannot be reclassified as rule not applicable to waive coverage.
                for item in report.items:
                    if item.verdict=="not_applicable" and item.rule_id not in {"R3-U02","R3-U03"}:
                        raise ValueError("unjustified_not_applicable:"+item.rule_id)
                    if item.verdict=="not_applicable" and item.rule_id=="R3-U02" and task.protections:
                        raise ValueError("protection_review_required")
                    if item.verdict=="not_applicable" and item.rule_id=="R3-U03" and task.mode!="new":
                        raise ValueError("change_review_required")
                self.store.report(run_id,token,work_id+":"+name,report)
                self.store.event(run_id,"review_completed",{"work_item_id":name,"version_id":version.version_id,"content_hash":version.content_hash,
                    "input_fingerprint":input_fingerprint,"coverage":[r["rule_id"] for r in assigned],"started":started,"finished":time.time()})
                return report
        results=await asyncio.gather(*(one(name,rs) for name,rs in groups.items()),return_exceptions=True)
        reports=[]
        for result in results:
            if isinstance(result,BaseException):
                if isinstance(result,RunClosed):
                    raise result
                self.store.event(run_id,"review_incomplete",{"error":type(result).__name__,"code":str(result)[:150]})
            else:
                reports.append(result)
        return reports

    async def _design(self,run_id,token,task,config,context,semantic):
        candidates=[]
        for index in range(config.design_candidates):
            feedback=("本候选设计取舍: "+task.design_tradeoffs[index],) if config.design_candidates>1 else ()
            bp=await self._blueprint(run_id,token,task,config,context,feedback=feedback,semantic=semantic)
            candidates.append(bp)
        if len(candidates)>1:
            # All candidates already meet current hard gates. Preference remains explicit, never a model self-score.
            self.store.event(run_id,"design_candidates",{"hashes":[digest(c) for c in candidates],"distinct":len({digest(c) for c in candidates}),
                "selected_index":0,"reason":"均完成当前条件检查；采用教师列出的首个设计取舍，不使用模型自评分", "tradeoffs":task.design_tradeoffs})
        return candidates[0]

    async def _expand(self,run_id,token,task,config,bp,context,feedback=()):
        common={"task":task.model_dump(mode="json"),"blueprint":bp.model_dump(mode="json"),"context":context,"findings":list(feedback)}
        if config.segmented_expansion and len(task.conditions.session_minutes)>1:
            sem=asyncio.Semaphore(config.concurrency)
            async def segment(session):
                async with sem:
                    result=await self._call(run_id,token,config,"draft",{**common,"segment_session":session},SegmentProposal)
                expected={a.block_id for a in bp.activities if a.session==session}
                if result.session!=session or any(b.session!=session for b in result.blocks) or {b.block_id for b in result.blocks}!=expected:
                    raise ValueError("segment_boundary_mismatch")
                return result.blocks
            work=[asyncio.create_task(segment(i)) for i in range(1,len(task.conditions.session_minutes)+1)]
            try:
                groups=await asyncio.gather(*work)
            except BaseException:
                for item in work:
                    if not item.done(): item.cancel()
                await asyncio.gather(*work,return_exceptions=True)
                raise
            original=context.get("original")
            content=Content(conditions=task.conditions,blueprint=bp,blocks=tuple(b for group in groups for b in group),
                assumptions=tuple(original["assumptions"]) if original else bp.assumptions,
                source_gaps=tuple(original["source_gaps"]) if original else ("来源与教学适切性待复核",))
            self.store.event(run_id,"segmented_expansion",{"segments":len(groups),"shared_blueprint_hash":digest(bp),"single_atomic_commit":True})
        else:
            content=(await self._call(run_id,token,config,"draft",common,DraftProposal)).content
        if content.blueprint!=bp:
            raise ValueError("draft_changed_checked_blueprint")
        return content

    async def execute(self, run_id):
        row=self.store.read(run_id)
        if row["status"] in {"completed","stopped","failed","cancelled"}:
            self.recover_delivery(run_id)
            return
        token=self.store.acquire(run_id)
        if not token:
            return
        heartbeat=asyncio.create_task(self._heartbeat(run_id,token))
        task=TaskSpec.model_validate(row["task"])
        config=ProductConfig.model_validate(row["config"])
        route=Route.model_validate(row["route"])
        version=None
        reports=[]
        status,reason,check="completed","workflow_finished","not_checked"
        unresolved=[]
        try:
            if config.provider not in self.providers:
                raise RuntimeError("provider_unavailable")
            frozen=next((e["payload"] for e in self.store.events(run_id) if e["kind"]=="configuration_frozen"),None)
            if frozen is None or digest(frozen)!=digest(self.configuration_snapshot(config)):
                raise RuntimeError("configuration_version_changed")
            base_content=self._base(task,row["owner"])
            base=self.store.version(task.base_version_id,row["owner"]) if task.base_version_id else None
            recovered=self.store.latest_candidate(run_id,digest(task))
            if task.mode!="new":
                if not task.allowed_paths and not (task.restructure and task.design_change_authorized):
                    raise NeedsInput("请选择允许修改的具体段落或字段")
                for p in task.protections:
                    try:
                        pointer_get(base_content.model_dump(mode="json"),p.path)
                    except ValueError:
                        raise NeedsInput("保护内容无法可靠定位: "+p.path) from None
                    if task.source_id and p.kind=="exact":
                        parsed=self.store.upload(task.source_id,row["owner"])
                        exact_paths=[]
                        for index,block in enumerate(parsed.blocks):
                            if block.kind=="table":
                                exact_paths.extend(f"/blocks/{index}/rows/{r}/{c}" for r,cells in enumerate(block.rows) for c in range(len(cells)))
                            else:
                                exact_paths.append(f"/blocks/{index}/text")
                        needed=[path for path in exact_paths if path==p.path or path.startswith(p.path+"/") or p.path.startswith(path+"/")]
                        if not needed or any(path not in parsed.locator_map for path in needed):
                            raise NeedsInput("原样保护内容的原文映射不完整: "+p.path)
                    if p.path.startswith("/conditions"):
                        newer=base_content.model_dump(mode="json")
                        newer["conditions"]=task.conditions.model_dump(mode="json")
                        if canonical(pointer_get(base_content.model_dump(mode="json"),p.path))!=canonical(pointer_get(newer,p.path)):
                            raise NeedsInput("本次条件与保留要求冲突: "+p.path)
                if route.path=="complex" and not task.design_change_authorized:
                    raise NeedsInput("教学目标、课时或依赖变化需要明确整体设计修改授权")
                # Local field authorization must be locatable before sending any model request.
                for path in task.allowed_paths:
                    pointer_get(base_content.model_dump(mode="json"),path)
                if task.allowed_paths and all(any(p.kind=="exact" and (path==p.path or path.startswith(p.path+"/")) for p in task.protections) for path in task.allowed_paths):
                    raise NeedsInput("允许修改范围全部被原样保护，需解决冲突")
                if route.path=="complex" and (not permitted("/blocks",task.allowed_paths) or not permitted("/blueprint",task.allowed_paths)):
                    raise NeedsInput("整体设计需允许 /blocks 和 /blueprint；当前授权范围不足")
            context={"known":{"learner_information":task.conditions.learner_information,"resources":task.conditions.resources,"sources":task.conditions.sources},
                     "assumptions":["采用显示的课时安排"],"missing":[name for name,value in (("学情",task.conditions.learner_information),("资源",task.conditions.resources),("教材与课标原文",task.conditions.sources)) if not value],
                     "retrieval":"not_configured","original":base_content.model_dump(mode="json") if base_content else None}
            prior_context=next((event["payload"]["context"] for event in reversed(self.store.events(run_id))
                if event["kind"]=="context_frozen" and event["payload"].get("task_hash")==digest(task)),None)
            if prior_context is not None:
                context=prior_context
            elif config.retrieval_enabled:
                self.store.guard(run_id,token)
                timing=self.store.read(run_id)
                remaining=config.active_timeout-timing["active_seconds"]-max(0,time.time()-(timing["active_started"] or time.time()))
                try:
                    context["retrieval"]=await asyncio.wait_for(self.source_retriever.retrieve(task),timeout=max(.001,min(10,config.request_timeout,remaining)))
                except TimeoutError:
                    self.store.guard(run_id,token)  # Active deadline is a resource stop, not an empty error.
                    raise RuntimeError("source_retrieval_timeout") from None
                self.store.guard(run_id,token)
            self.store.event(run_id,"context_frozen",{"context":context,"task_hash":digest(task),"route":route.model_dump()})
            if task.source_id and base is None and recovered is None:
                # Imported normalized content remains explicitly incomplete; this is not generated teaching content.
                base=self.store.commit(run_id,token,base_content,None,(),"import:"+digest(task))
                self.store.event(run_id,"source_normalized",{"source_id":task.source_id,"version_id":base.version_id,"filled_missing_content":False})
            self.store.stage(run_id,token,"设计活动" if route.path!="local_patch" else "优化指定内容")
            if route.path=="complex":
                prep={"content":context["known"]["sources"],"learners":context["known"]["learner_information"],"resources":context["known"]["resources"]}
                self.store.workset(run_id,"prepare:"+run_id+":"+digest(task),{"schema_version":"2","input_fingerprint":digest(task),"work_items":[{"id":key,"required":True,"mode":"program"} for key in prep]})
                self.store.event(run_id,"complex_preparation",{"packets":prep,"gaps":context["missing"],"retrieval":context["retrieval"],"candidates":config.design_candidates,"segmented":config.segmented_expansion})
            if recovered:
                content,changes=recovered.content,recovered.changes
                self.store.event(run_id,"candidate_recovered",{"version_id":recovered.version_id,"strategy":"resume_checks_on_latest_committed_candidate"})
            elif route.path=="local_patch":
                proposal=await self._call(run_id,token,config,"patch",{"task":task.model_dump(mode="json"),"base":base.model_dump(mode="json"),"context":context,"findings":[]},PatchProposal)
                content,changes=apply_patch_proposal(base,task,proposal)
            elif route.variant=="single_call_experiment":
                self.store.event(run_id,"single_call_experiment",{"blueprint_checked_before_draft":False})
                try:
                    combined=await self._call(run_id,token,config,"single_call",{"task":task.model_dump(mode="json"),"context":context},SingleProposal)
                    if combined.content.blueprint!=combined.blueprint:
                        raise ValueError("single_blueprint_body_mismatch")
                    content=combined.content
                    errors=content_errors(content,task,base_content)
                    if errors:
                        raise ValueError(";".join(errors))
                except (ValueError,RuntimeError) as exc:
                    self.store.event(run_id,"single_call_fallback",{"reason":str(exc)[:160]})
                    bp=await self._blueprint(run_id,token,task,config,context,feedback=("实验组合生成失败，恢复标准设计流程",))
                    content=(await self._call(run_id,token,config,"draft",{"task":task.model_dump(mode="json"),"blueprint":bp.model_dump(mode="json"),"context":context},DraftProposal)).content
                changes=tuple(diff(base_content.model_dump(mode="json"),content.model_dump(mode="json"))) if base_content else ()
            else:
                bp=await self._design(run_id,token,task,config,context,semantic=route.path=="complex")
                content=await self._expand(run_id,token,task,config,bp,context)
                changes=tuple(diff(base_content.model_dump(mode="json"),content.model_dump(mode="json"))) if base_content else ()
            errors=content_errors(content,task,base_content)
            if errors:
                if any("protection" in x for x in errors):
                    raise NeedsInput(";".join(errors))
                raise ValueError(";".join(errors))
            if base_content and route.path=="complex":
                # Full redesign only if broad content change is explicitly authorized.
                if not permitted("/blocks",task.allowed_paths) or not permitted("/blueprint",task.allowed_paths):
                    raise NeedsInput("整体设计需允许 /blocks 和 /blueprint；当前授权范围不足")
            version=recovered or self.store.commit(run_id,token,content,base.version_id if base else None,changes,"candidate:"+digest({"task":task.model_dump(),"content":content.model_dump()}))
            hashes={version.content_hash}
            previous_problems=None
            for round_number in range(config.revision_rounds+1):
                self.store.stage(run_id,token,"检查与修改")
                reports=await self._review(run_id,token,task,config,version)
                _,rules=self.registry.resolve(config)
                check,unresolved=aggregate_reports(reports,[r["rule_id"] for r in rules],self.providers[config.provider].mode=="simulated")
                revision=next((event["payload"] for event in reversed(self.store.events(run_id))
                    if event["kind"]=="revision_implemented" and event["payload"]["to"]==version.version_id),None)
                if revision:
                    by_id={item.rule_id:item.verdict for report in reports for item in report.items}
                    prior={item.rule_id:item.verdict for report in self.store.reports(run_id,revision["from"]) for item in report.items}
                    regressed=[rule for rule,verdict in prior.items() if verdict in {"satisfied","not_applicable"} and by_id.get(rule)=="unsatisfied"]
                    self.store.event(run_id,"revision_verification",{"version_id":version.version_id,
                        "issues":{rule:"verified_fixed" if by_id.get(rule)=="satisfied" else "unresolved" for rule in revision["issues"]},
                        "regressed":regressed,"unverified_previous":[rule for rule,verdict in prior.items() if verdict=="satisfied" and by_id.get(rule) in {None,"undetermined"}]})
                if task.protections and any(p.kind=="semantic" for p in task.protections):
                    preservation=next((i for r in reports for i in r.items if i.rule_id=="R3-U02"),None)
                    if not preservation or preservation.verdict!="satisfied":
                        check="incomplete"
                        unresolved.append("语义保留待复核")
                problems=[i for r in reports for i in r.items if i.verdict=="unsatisfied"]
                # Group by stable rule + targets, preserve deferred findings explicitly.
                unique={digest({"rule":i.rule_id,"targets":i.target_paths}):i for i in problems}
                groups,deferred_groups=opinion_groups(list(unique.values()))
                accepted=[x for group in groups for x in group]
                deferred=[x for group in deferred_groups for x in group]
                self.store.event(run_id,"revision_opinions",{"version_id":version.version_id,"accepted":[x.model_dump() for x in accepted],"deferred":[x.model_dump() for x in deferred],
                    "accepted_group_count":len(groups),"groups":[[x.rule_id for x in group] for group in groups],"round":round_number,
                    "dispositions":{x.rule_id:("merged" if len(group)>1 else "accepted") for group in groups for x in group}})
                if not problems or check=="incomplete":
                    reason="requirements_satisfied" if check=="checks_satisfied" else "draft_requires_review"
                    break
                conflicts=[group for group in groups if len({x.suggested_action for x in group if x.suggested_action.strip()})>1]
                if conflicts:
                    validation=await self._call(run_id,token,config,"targeted_validation",{
                        "task":task.model_dump(mode="json"),"version":version.model_dump(mode="json"),
                        "question":"这些对相同范围的修改意见能否在当前授权内同时满足？satisfied表示可兼容合并；冲突或证据不足不得判通过。",
                        "conflicts":[[x.model_dump(mode="json") for x in group] for group in conflicts]},SemanticVerdict)
                    for path in validation.target_paths:
                        pointer_get(version.content.model_dump(mode="json"),path)
                    self.store.event(run_id,"conflict_validation",validation)
                    if validation.verdict!="satisfied":
                        raise NeedsInput("评审意见仍有实质冲突或证据不足，请补充取舍要求")
                signature=digest(sorted(unique))
                if signature==previous_problems:
                    status,reason="stopped","revision_stagnation"
                    break
                previous_problems=signature
                if round_number>=config.revision_rounds:
                    status,reason="stopped","revision_limit"
                    break
                paths=tuple(dict.fromkeys(p for item in accepted for p in item.target_paths))
                design=any(p.startswith("/blueprint") or any("/"+k in p for k in ("minutes","goal_ids","evidence_ids","resources","depends_on")) for p in paths)
                if task.mode!="new" and (any(not permitted(p,task.allowed_paths) for p in paths) or (design and not task.design_change_authorized)):
                    raise NeedsInput("评审建议影响授权范围以外的目标或依赖，请补充修改范围")
                self.store.consume_revision(run_id,token,"review:"+version.version_id+":"+signature)
                feedback=[i.model_dump(mode="json") for i in accepted]
                previous=version
                if design:
                    bp=await self._blueprint(run_id,token,task,config,context,feedback=feedback,semantic=True)
                    content=await self._expand(run_id,token,task,config,bp,context,feedback)
                    changes=tuple(diff(version.content.model_dump(mode="json"),content.model_dump(mode="json")))
                else:
                    patch_task=TaskSpec.model_validate({**task.model_dump(),"allowed_paths":paths or task.allowed_paths})
                    proposal=await self._call(run_id,token,config,"patch",{"task":patch_task.model_dump(mode="json"),"base":version.model_dump(mode="json"),"findings":feedback,"context":context},PatchProposal)
                    content,changes=apply_patch_proposal(version,patch_task,proposal)
                errors=content_errors(content,task,base_content)
                if errors:
                    raise ValueError(";".join(errors))
                if digest(content) in hashes:
                    status,reason="stopped","content_oscillation_or_no_change"
                    break
                hashes.add(digest(content))
                version=self.store.commit(run_id,token,content,previous.version_id,changes,"revision:"+digest({"task":task.model_dump(),"parent":previous.version_id,"content":content.model_dump()}))
                self.store.event(run_id,"revision_implemented",{"from":previous.version_id,"to":version.version_id,"issues":[i.rule_id for i in accepted],"status":"implemented","verified_fixed":False})
        except NeedsInput as exc:
            status,reason,check="waiting_input",str(exc),"incomplete"
            unresolved.append(reason)
        except RunClosed:
            status,reason,check="cancelled","teacher_cancelled_or_lease_lost","incomplete"
        except BudgetExceeded as exc:
            status,reason,check="stopped",str(exc),"incomplete"
            unresolved.append(reason)
        except asyncio.CancelledError:
            status,reason,check="stopped","worker_interrupted","incomplete"
            unresolved.append(reason)
        except Exception as exc:
            status,reason,check="failed",str(exc)[:240],"incomplete"
            self.store.event(run_id,"workflow_error",{"type":type(exc).__name__,"code":reason})
            unresolved.append(reason)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        finished=self.store.finish(run_id,token,status,check,reason)
        try:
            current=self.store.read(run_id)
        except KeyError:
            return  # A cancelled task may have been explicitly deleted while its request settled.
        if not finished and current["status"]!="cancelled":
            return  # An obsolete worker cannot publish a delivery after losing its lease.
        # Cancellation may have won the race; use the actual persisted status.
        status=current["status"]
        if version is None:
            candidates=[v for v in self.store.versions(run_id) if v.constraint_hash==digest(task)]
            version=candidates[-1] if candidates else None
        if version and status not in {"running","queued"}:
            # Never attach a report from an older candidate to the delivery.
            reports=[r for r in reports if r.version_id==version.version_id]
            delivery=ProductDelivery(run_id=run_id,version=version,route=route,run_status=status,check_status=current["check_status"],
                model_mode=self.providers[config.provider].mode if config.provider in self.providers else "real",reports=tuple(reports),
                unresolved=tuple(unresolved)+(() if current["check_status"]=="checks_satisfied" else ("交付为待复核稿；暂无满足全部当前要求的推荐版本",)),stop_reason=current["reason"] or reason,
                recommended_version_id=version.version_id if current["check_status"]=="checks_satisfied" else None)
            try:
                self.store.save_delivery(delivery)
                self.export(run_id)
            except (RunClosed,KeyError):
                return  # A concurrent explicit deletion or newer head owns the final state.

    def export(self, run_id, formats=("json","md","docx")):
        from .document_io import render_json,render_markdown,render_docx
        delivery_id,delivery=self.store.delivery(run_id)
        if delivery is None:
            self.recover_delivery(run_id,export=False)
            delivery_id,delivery=self.store.delivery(run_id)
            if delivery is None:
                raise ValueError("尚无冻结的交付快照")
        renderers={"json":render_json,"md":render_markdown,"docx":render_docx}
        for fmt in formats:
            if fmt not in renderers:
                raise ValueError("不支持的导出格式")
            try:
                data=renderers[fmt](delivery)
                if isinstance(data,str):
                    data=data.encode("utf-8")
                if not data:
                    raise ValueError("empty_export")
                if self.store.export_result(delivery_id,run_id,fmt,data) is False:
                    return  # The frozen delivery was deleted during rendering.
            except Exception as exc:
                self.store.export_result(delivery_id,run_id,fmt,None,type(exc).__name__)

    def summary(self, run_id, owner):
        self.store.read(run_id,owner)
        self.recover_delivery(run_id)
        row=self.store.read(run_id,owner)
        _,delivery=self.store.delivery(run_id)
        return {**{k:v for k,v in row.items() if k not in {"owner","idem","request_hash"}},
            "versions":[v.model_dump(mode="json") for v in self.store.versions(run_id)],
            "delivery":delivery.model_dump(mode="json") if delivery else None,
            "reports":[r.model_dump(mode="json") for r in self.store.reports(run_id)],
            "exports":self.store.exports(run_id),"usage":self.store.usage(run_id),"events":self.store.events(run_id)}

    def recover_delivery(self,run_id,export=True):
        """Recover finalization only from stored content/reports; never invoke a model."""
        row=self.store.read(run_id)
        if row["status"] in {"running","queued","waiting_input"} or not row["head"]:
            return
        delivery_id,delivery=self.store.delivery(run_id)
        if delivery is None:
            version=self.store.version(row["head"],row["owner"])
            task=TaskSpec.model_validate(row["task"])
            if version.constraint_hash!=digest(task):
                return
            config=ProductConfig.model_validate(row["config"])
            reports=self.store.reports(run_id,version.version_id)
            frozen=next((e["payload"] for e in self.store.events(run_id) if e["kind"]=="configuration_frozen"),{})
            mode=frozen.get("provider_mode",self.providers[config.provider].mode if config.provider in self.providers else "real")
            rules=frozen.get("rules")
            if rules:
                inferred,unresolved=aggregate_reports(reports,[r["rule_id"] for r in rules],mode=="simulated")
            else:
                inferred,unresolved="incomplete",["冻结规则快照缺失，不能恢复通过结论"]
            # Persisted outcome can be downgraded on missing proof, never upgraded by recovery.
            check=row["check_status"] if inferred==row["check_status"] else "incomplete"
            if check!=row["check_status"]:
                with self.store.connect() as db:
                    db.execute("UPDATE p_runs SET check_status='incomplete' WHERE run_id=? AND status=?",(run_id,row["status"]))
            delivery=ProductDelivery(run_id=run_id,version=version,route=Route.model_validate(row["route"]),run_status=row["status"],check_status=check,
                model_mode=mode,reports=tuple(reports),unresolved=tuple(unresolved)+("由持久稿件与检查恢复交付；未重新生成",),stop_reason=row["reason"] or "recovered_delivery",
                recommended_version_id=version.version_id if check=="checks_satisfied" else None)
            self.store.save_delivery(delivery)
            self.store.event(run_id,"delivery_recovered",{"version_id":version.version_id,"model_calls_added":0})
        if export:
            existing={x["format"] for x in self.store.exports(run_id)}
            missing=tuple(fmt for fmt in ("json","md","docx") if fmt not in existing)
            if missing:
                self.export(run_id,missing)

    async def worker(self, stop: asyncio.Event):
        # One dispatcher per process; SQLite leases coordinate multiple local processes.
        while not stop.is_set():
            self.store.recover_expired()
            for run_id in self.store.queued():
                if run_id not in self._tasks and len(self._tasks)<2:
                    self._tasks[run_id]=asyncio.create_task(self.execute(run_id))
            for run_id,work in list(self._tasks.items()):
                if work.done():
                    with contextlib.suppress(Exception):
                        work.result()
                    self._tasks.pop(run_id,None)
            try:
                await asyncio.wait_for(stop.wait(),timeout=.2)
            except TimeoutError:
                pass
        for work in self._tasks.values():
            work.cancel()
        await asyncio.gather(*self._tasks.values(),return_exceptions=True)
        self._tasks.clear()
