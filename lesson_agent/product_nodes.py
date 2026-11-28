"""Inspectable logical node registry; merged calls retain explicit logical coverage."""
from __future__ import annotations
from .contracts import NodeSpec
from .product_contracts import *


class ProductNodeRegistry:
    def __init__(self):
        self._specs={}
        self._outputs={}
        definitions=[
            ("N00","校验当前输入与授权",TaskSpec,TaskSpec,()),
            ("N10","读取原件或明确基础稿",TaskSpec,Content,()),
            ("N20","冻结条件、保护和范围",TaskSpec,TaskSpec,()),
            ("N21","整理内容与来源",TaskSpec,Conditions,()),
            ("N22","整理已知学情与假设",TaskSpec,Conditions,()),
            ("N23","整理资源与课时",TaskSpec,Conditions,()),
            ("N24","汇合准备与缺口",TaskSpec,Route,()),
            ("N30","目标设计（与 N31/N32 同次调用）",TaskSpec,Blueprint,("blueprint",)),
            ("N31","学习证据（与 N30/N32 同次调用）",TaskSpec,Blueprint,("blueprint",)),
            ("N32","活动蓝图（与 N30/N31 同次调用）",TaskSpec,Blueprint,("blueprint",)),
            ("N33","程序与条件式语义蓝图检查",Blueprint,SemanticVerdict,("blueprint_review",)),
            ("N40","正文或受限补丁提案",ModelRequest,ModelResponse,("draft","patch","single_call")),
            ("N41","唯一原子内容提交器",Content,ProductVersion,()),
            ("N42","全局硬条件与保护检查",Content,SemanticVerdict,()),
            ("N50-A","内容与当前要求 R1/R3",ProductVersion,ReviewReport,("review",)),
            ("N50-B","教学与实施 R2/R4",ProductVersion,ReviewReport,("review",)),
            ("N60","覆盖、定位、版本汇合",ReviewReport,SemanticVerdict,("targeted_validation",)),
            ("N70","有限修订与停止",ReviewReport,PatchProposal,()),
            ("N80","冻结交付并独立导出",ProductVersion,ProductDelivery,()),
        ]
        dependencies={
            "N00":(),"N10":("N00",),"N20":("N00","N10"),
            "N21":("N20",),"N22":("N20",),"N23":("N20",),"N24":("N21","N22","N23"),
            "N30":("N24",),"N31":("N30",),"N32":("N31",),"N33":("N32",),
            "N40":("N20","N33"),"N41":("N40","N42"),"N42":("N40",),
            "N50-A":("N41",),"N50-B":("N41",),"N60":("N50-A","N50-B"),
            "N70":("N60",),"N80":("N41","N60","N70"),
        }
        for node,purpose,inp,out,capabilities in definitions:
            self.register(NodeSpec(node_id=node,spec_version="2.0",purpose=purpose,
                applicability_rule="按 ExecutionPolicy 和已冻结任务选择；缺失检查不当作通过",
                required_inputs=(inp.__name__,),upstream_dependencies=dependencies[node],input_schema=inp.model_json_schema(),output_schema=out.model_json_schema(),
                reads=("frozen_task","explicit_base","versioned_configuration"),allowed_proposals=capabilities,
                allowed_writes=("immutable_version",) if node=="N41" else (),provider_capabilities=capabilities,
                prompt_version="2.0",rubric_versions=("2.0",),timeout_policy="min(request_timeout, remaining_active_timeout)",
                retry_policy="one additional attempt; no hidden transport retry",budget_policy="atomic task and project per currency reservation",
                success_rule="validated output and exact frozen bindings; execution completion is separate from verdict",
                skip_rule="record applicability reason; required missing work prevents pass",failure_rule="record reason and preserve usable draft",
                invalidation_dependencies=("task_hash","content_hash","blueprint_hash","profile_version","rules_version","prompt_version"),
                acceptance_case_ids=("T01","T02","T04","T14"),role="review" if node.startswith("N50") else "pipeline"),out)

    def register(self,spec,output_type):
        if spec.node_id in self._specs:
            raise ValueError("节点版本不可覆盖")
        self._specs[spec.node_id]=spec
        self._outputs[spec.node_id]=output_type

    def validate(self,node_id,payload):
        return self._outputs[node_id].model_validate(payload)

    def specs(self):
        return tuple(self._specs.values())

    def coverage(self,operation):
        return tuple(s.node_id for s in self._specs.values() if operation in s.provider_capabilities)
