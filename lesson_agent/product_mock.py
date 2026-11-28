"""Deterministic offline provider. It never claims to perform semantic assessment."""
import asyncio
import copy
from .product_contracts import *
from .product_rules import pointer_get


class MockProductProvider:
    mode="simulated"
    def __init__(self, name="mock-a", delay=.005):
        self.name=name
        self.model_id=name+"/2"
        self.delay=delay
        self.requests=[]

    def estimate(self, request):
        return 0.,None,"simulated"

    async def generate(self, request: ModelRequest, permit=None):
        self.requests.append(request)
        await asyncio.sleep(self.delay)
        value=request.input
        if request.operation in {"blueprint","single_call"}:
            task=TaskSpec.model_validate(value["task"])
            activities=[]
            for session,minutes in enumerate(task.conditions.session_minutes,1):
                for i,part in enumerate((minutes//3,minutes//3,minutes-2*(minutes//3))):
                    activities.append(Block(block_id=f"s{session}_step{i+1}",session=session,minutes=part,
                        text=("观察材料","比较与说明","应用与反馈")[i],goal_ids=("goal_1",),evidence_ids=("evidence_1",),
                        teacher_action="展示与课题相关的材料需求，说明观察方法。",student_task="记录观察，比较至少两项信息并说明依据。",
                        question=f"关于{task.conditions.topic}，你观察到什么差异？哪些证据支持你的解释？",
                        expected_output="包含观察记录、比较和理由的学习单。",feedback="如果缺少证据，示范一次比较，学生据此重写解释并互查。",
                        support="提供记录表和表达句式；适用性待教师按学情确认。",depends_on=(activities[-1].block_id,) if activities else ()))
            bp=Blueprint(goals=(Objective(goal_id="goal_1",description="围绕"+task.conditions.topic+"比较材料并表达认识",observable_performance="提交包含具体依据的说明"),),
                         evidence=(LearningEvidence(evidence_id="evidence_1",goal_ids=("goal_1",),task="比较材料并写出说明",criterion="至少引用两项观察，说明它们与结论的关系",feedback="缺证据时回看记录并补充理由"),),activities=tuple(activities),
                         assumptions=("离线模拟样例，材料需教师准备，未进行学科事实验证",)+tuple(str(x) for x in value.get("feedback",()) if str(x).startswith("本候选设计取舍:")))
            if request.operation=="blueprint":
                out=bp.model_dump(mode="json")
            else:
                content=Content(conditions=task.conditions,blueprint=bp,blocks=bp.activities,assumptions=bp.assumptions,source_gaps=("未配置资料检索",))
                out=SingleProposal(blueprint=bp,content=content).model_dump(mode="json")
        elif request.operation=="draft":
            task=TaskSpec.model_validate(value["task"])
            bp=Blueprint.model_validate(value["blueprint"])
            if value.get("segment_session"):
                session=value["segment_session"]
                out=SegmentProposal(session=session,blocks=tuple(b for b in bp.activities if b.session==session)).model_dump(mode="json")
                return ModelResponse(output=out,actual_model=self.model_id,usage=ModelUsage(actual_cost=0,input_tokens=0,output_tokens=0),latency_ms=self.delay*1000)
            original=value.get("context",{}).get("original")
            out=DraftProposal(content=Content(conditions=task.conditions,blueprint=bp,blocks=bp.activities,
                assumptions=tuple(original["assumptions"]) if original else bp.assumptions,
                source_gaps=tuple(original["source_gaps"]) if original else ("教材、课标原文未核实；未配置检索",))).model_dump(mode="json")
        elif request.operation=="patch":
            base=ProductVersion.model_validate(value["base"])
            task=TaskSpec.model_validate(value["task"])
            ops=[]
            for path in task.allowed_paths:
                before=pointer_get(base.content.model_dump(mode="json"),path)
                if isinstance(before,str):
                    ops.append(PatchOperation(path=path,before=before,after=before+"\n"+"优化建议（模拟）："+task.intent,reason="模拟展示授权范围内的修改，需教师复核"))
                    break
            if not ops:
                raise ValueError("mock_patch_requires_text_leaf")
            out=PatchProposal(base_version_id=base.version_id,base_content_hash=base.content_hash,operations=tuple(ops)).model_dump(mode="json")
        elif request.operation=="review":
            version=ProductVersion.model_validate(value["version"])
            out=ReviewReport(version_id=version.version_id,content_hash=version.content_hash,input_fingerprint=value["input_fingerprint"],items=tuple(
                ReviewItem(rule_id=r["rule_id"],dimension=r["dimension"],verdict="undetermined",applicability_reason="离线工程样例覆盖此项，但未调用真实语义评审",
                    target_paths=("/blocks/0",),evidence_refs=("/blocks/0",),reason="模拟后端不判断真实教学质量",blocking=True,required_information=("真实模型及教师复核",)) for r in value["rules"])).model_dump(mode="json")
        else:
            out=SemanticVerdict(verdict="undetermined",reasons=("模拟蓝图语义检查，待真实模型及教师复核",)).model_dump(mode="json")
        return ModelResponse(output=out,actual_model=self.model_id,usage=ModelUsage(input_tokens=0,output_tokens=0,actual_cost=0),latency_ms=self.delay*1000)
