# Jev 对照：离线回放与证据边界

当前结论：**证据不足，主流程保持关闭**。适配器和可重跑对照工具已实现；没有真实 Jev/DeepSeek 对照或教师独立标注，因此不报告提速百分比、准确率或教学效果。

## 直接重跑

```powershell
python -m lesson_agent.decision_experiments --output runtime/experiments/jev-offline.json
python -m pytest tests/test_model_backends.py tests/test_decision_experiments.py -q
```

第一条命令只运行四个合成 D1 样例的离线规则/通用模型/Jev 回放。通用模型及 Jev 结果明确标作 simulated，延迟零是测试占位，并非 API 测量；标签为 draft，不进入准确率统计。该 CLI 不加载凭据、不能发送收费请求。

已有冻结样例及真实调用记录后：

```powershell
python -m lesson_agent.decision_experiments --cases runtime/experiments/cases.json --records runtime/experiments/records.json --plan runtime/experiments/plan.json --output runtime/experiments/report.json
```

输入是 `ExperimentCase`、`ReplayRecord` JSON 数组及 `ExperimentPlan` JSON，模型定义在 `lesson_agent/decision_experiments.py`。默认示例报告同时输出这些可复用结构。真实调用由受控中央调度运行并签发 permit，记录随后交给回放程序；本工具没有绕过账本的 live 开关。

## 有限采集入口

独立采集 CLI 使用同一个 `ProductStore` 两级账本、租约和预算。默认零网络，不读取凭据：

```powershell
python -m lesson_agent.live_experiments --cases runtime/experiments/cases.json --plan runtime/experiments/plan.json --output runtime/experiments/collection.json
```

只有用户明确批准供应商、资料范围和费用后，才由操作者显式添加 `--execute-paid --env-file <授权配置路径> --pricing-file <价格配置路径>`。收费模式还要求 `--cases`，配置必须启用收费许可、列出两家实际供应商、限定资料 scope、填写正预算和币种、提供密钥，并设置 `JEV_MODE=shadow`。价格文件含 `providers`（每家 `PriceSchedule` 的版本、币种、输入/输出费率）、`project_budgets` 与 `experiment_budgets`，不提供猜测费率。两家供应商共享默认 `runtime/lesson-agent.sqlite3` 项目账本；不要换空数据库规避历史费用。多币种仅分开累计，不换算。

每次调用先在账本事务中预留并检查所有币种的未知用量，随后签发 permit；完成后结算。已知失败最多重试一次，未知用量保留预留并阻断后续收费。相同 `--experiment-id` 只返回已存证据，不重发；中断后核对账本，再使用新实验身份进行显式新采集。供应商请求 ID 与唯一账本请求 ID 保留映射，shadow 只记录实际 Jev observation，不把规则结果冒充 Jev。

输出包含 collection 及 `.cases.json`、`.records.json`、`.plan.json`、`.replay.json`，可继续用离线回放 CLI 检查。注入测试 transport 一律标记 simulated。当前只执行 MockTransport 测试，没有运行收费采集，真实对照证据仍然不足。

## 冻结与隔离

对照使用同一 decision ID、question version、state、criteria 和 input fingerprint。`frozen_input_hash()` 哈希所有语义输入；回放拒绝不匹配结果、重复记录与选项外决定。`assigned_split(original_document_id, seed)` 确定调试/验证拆分，同一原始教案的所有版本必须同组；校验显式拒绝跨组泄漏。样例、计划和结果各有哈希。

标签来源仅允许可核查事实、独立人工、教师审核、草稿或未标注。独立标签必须附证据。DeepSeek 输出不能作为参考真值；草稿/未标注不进入错误率统计。保留 unknown/insufficient_information，不能为提高准确率删掉困难案例。

记录保存供应商实际模型、原始分布、置信信息、执行状态、回退、用量、价格版本、请求 ID、尝试次数。重试记录须逐次提供用量及延迟，防止只统计成功尝试。真实记录必须标 captured_real 并提供对应请求 ID；文件真实性仍依赖可核对的中央调用账本，离线回放不伪称能证明外部文件真实。

## 报告口径

按调试/验证集及 rules/generic/jev 分别报告样本数、独立标签数、错误分流、各类别误报/漏检、混淆项、弃权、回退、错误与重试、p50/p95/min/max 延迟、已知 token 和 unknown 次数。费用按币种分别累计；未知费用不能填零，不做隐式汇率换算。shadow 的双模型成本不能伪装成只用 Jev 的替代成本。

默认计划冻结样本下限、额外错误分流/漏检允许量、延迟目标和质量阈值状态。示例参数仅用于工程演示，不是已确认 SLA。样本/标签/真实对照/质量阈值/端到端记录不足时报告 evidence_insufficient；满足输入门槛最多标为 candidate_for_independent_review，从不修改 Jev 开关。

两后端必须覆盖冻结的完整验证集；仅完成共同前缀即使超过最低样本数也不能正向推荐，`validation_coverage` 明列缺失 case ID。失败/回退、缺失分布、未知 token/价格版本或未测量延迟均保留证据缺口。采集尚未完成或共享账本仍有未知/过期请求时，采集报告强制为 evidence_insufficient。

## 仍需补齐的验证

1. 在明确资料范围与预算内，对冻结验证集运行真实通用模型与 Jev；核对模型版本、供应商账单和未知用量。
2. 目标学科教师独立标注，保留合理分歧，审核错误分流和漏检允许门槛；只凭合成样例无法确定专业质量。
3. 固定生成模型、量规、并发和预算，端到端只替换 D1；分别采集首稿可见、必需检查完成、最终文件就绪时间，以及修订、未解决项、失败和硬约束新增破坏。节点 p95 下降不能直接宣称总体提速。
4. 独立审查原始调用记录与教师标签；更换问题、阈值、模型或量规后重新验证。当前没有上述真实记录，保持 off。

接口依据为 [TypeSafe API](https://docs.typesafe.ai/api) 与 [Vercel evaluation HTTP API](https://vercel.com/docs/ai-gateway/modalities/evaluation)，2026-09-24 核对。TypeSafe 原生与 Gateway 的布尔命名不同，本次首轮采用双方都有的 choice，不混用聊天接口或补写供应商未返回的解释。
