# M1 / M1.5 模型模块独立审查

审查日期：2026-09-24。审查者为 `baseline_audit` subagent，未编写被审的模型/实验模块；本轮只读生产代码，使用合成数据与 `httpx.MockTransport` 隔离复现，不读取本地密钥，不进行收费调用。

## 快照与检查

代码为未提交工作区；基线 HEAD `e4d80f3dfd43d0db1fd3b36393be77a9333a2a84`。

- `lesson_agent/model_backends.py` SHA256：`8BA2126CCF12378E7AD24A9BEB30734210795ACA9B9E65F82179CD38D1F966A7`。
- `lesson_agent/decision_experiments.py` SHA256：`7BF401C2E3D0A2E349E7966407BADC04A79FD7ADC1F154CA9662272674C816FA`。
- `python -m pytest -q -p no:cacheprovider --basetemp runtime/review-models tests/test_model_backends.py tests/test_decision_experiments.py` → **45 passed in 0.13s**。
- 审查覆盖付费授权前置检查、预留参数、真实错误无 mock 回退、单次传输、JSON/schema 验证、Jev off/shadow/enabled、供应商格式与回放比较。

## 确定发现（原始快照，关闭证据见复查记录）

### MR01 · 中：Jev 的非法实际模型字段可逃逸失败回退

位置：`model_backends.py:574–595`。

触发：200 响应满足其它正常 choice 字段，但 `model={"invalid":"shape"}`。主分支正确识别非字符串，抛出 `actual_model_missing`；异常处理再次把这个非空对象传给 `DecisionResultV2.actual_model`，导致新的 `ValidationError` 逃逸。无法保证统一返回 failed/abstain，可能破坏实验采集任务的稳定结算和错误记录。

隔离复现输出：`malformed_model_escaped ValidationError`。使用 `ProviderSettings(jev_mode="enabled", jev_allowlist=("D1",), ...)`、合成单价与合法测试 permit，`MockTransport` 返回上述模型字段；未发送网络请求。

修复建议：保留一个可信的配置模型名作为失败记录；只有非空字符串响应才能覆盖它。增加对象/数组/数值模型字段反例，验证返回 failed/abstain、保留已知 usage、错误中不含原响应正文。

### MR02 · 中：失败决策耗时被记为 0，扭曲对照指标

位置：`model_backends.py:519–522`、`562–595`。

触发：MockTransport 异步等待 30ms 后抛 `httpx.ReadTimeout`。Jev 返回 `execution_status="timeout"`，但 `latency_ms=0.0`；通用决策在没有成功 ModelResponse 的错误分支也固定记录 0。认证失败、429、连接丢失等传输错误同样丢失真实等待时间。

隔离复现输出：`timeout_latency timeout 0.0`。回放 `_metrics` 直接汇总该值，使错误样本看起来没有耗时。未知费用会阻止当前默认启用建议，但不纠正指标本身。

修复建议：在每次决策/HTTP 请求外记录单调时钟，异常也保存实际延迟；有重试时分别记录所有尝试，不把失败等待时间丢掉。测试应检查延迟非零且包含受控等待，不依赖极短竞态阈值。

### MR03 · 中：冻结决策请求没有独立尝试 ID，外部有界重试不可运行

位置：`model_backends.py:219–221`、`443–444`、`498`、`565`。

触发：同一个适配器第一次接收 429，调用者按统一预算重新预留后，用同一冻结 DecisionRequest 发起一次允许的重试。`decision_request_id` 总是冻结请求的摘要；适配器 `_used_requests` 因第一次已经占用该 ID，第二次直接拒绝。

隔离 MockTransport 预设第一次 429、第二次成功，实测输出：`bounded_retry rate_limited request_already_attempted transport_calls 1`。GenericDecisionProvider 同样固定生成 ModelRequest.request_id。现有生成适配器允许调用方创建新请求 ID，而决策接口没有对应入口。

修复建议：为每次尝试提供独立 request/attempt ID，并独立绑定稳定的 decision_id、问题版本和输入指纹；同一尝试的重复投递仍应拒绝，新的授权尝试计入共享账本和总重试次数。不能通过修改语义输入或重新构造适配器来伪装重试。

### MR04 · 中：失败结果可被计入正确分流并获得候选建议

位置：`decision_experiments.py:94–118`、`129–158`、`202–206`。

触发：构造两个按固定种子分入 validation 的合成独立标签案例；generic 结果成功，Jev 的 `execution_status="failed"`、`fallback="provider_failure"`，但残留 outcome 与标签相同，且费用已知。输入结构目前合法，校验不会拒绝状态与结论矛盾，准确性仍把它当作正确分流。冻结方案设置最少 2 个样本、门槛审核与端到端状态已记录后，可得到候选建议。

隔离复现输出：`recommendation_with_all_jev_failures candidate_for_independent_review`；`jev_errors 2 wrong_routes 0 gaps []`。

这不是一次真实实验，不是伪造真实结论；它是故意不一致的回放输入反例。当前输出始终 `jev_enabled=false`，所以不会自动打开主流程，但正向候选建议依据不可靠。

修复建议：验证非成功结果的 outcome/弃权契约，未成功评估不能计入正确分流；质量门槛需包含错误/回退或将此类结果明确列入缺口。对 shadow 模式还应防止把用于业务的 rules 返回值误当作 Jev observation 录入。

## 已核对的有效边界

- 默认未授权与零预算在传输前拒绝；permit 校验供应商、范围、币种、请求 ID 和预留；价格有版本，缺失用量记录为 unknown。
- DeepSeek 单次传输关闭 SDK/HTTP 隐含重试、重定向与环境代理转发。失败不会返回 mock 正文。业务重试和共享账本由主编排负责，未把适配器自身的配置额度误当成完整项目预算实现。
- Jev off 与未允许决策不发请求；shadow 的业务返回保持规则基线，观察值独立保存；修改问题版本/选项后 enabled 拒绝继续使用旧资格。
- 回放固定输入哈希、问题、按原稿分组拆分；模型输出不能成为标签来源；币种分开；默认合成案例结论为证据不足，始终不自动启用 Jev。

## 官方接口核对与验证边界

本轮只读核对 [TypeSafe API](https://docs.typesafe.ai/api)：直连使用 state/questions，choice 返回 choice/probabilities，答案 ID 对应问题 ID。当前首版只实现 D1 choice，未假装实现 noul/score。

核对 [Vercel Jev HTTP 接入说明](https://vercel.com/changelog/ai-gateway-now-supports-typesafe-clients-and-http-api-for-jev)：Gateway 新接入采用 `/v1/evaluate` 与 `typesafe-ai/jev`，与项目已有用户环境约定一致。更详细 evaluation 文档两次获取超时；没有把 MockTransport 成功描述成真实协议连通。

核对 [DeepSeek JSON Output](https://api-docs.deepseek.com/guides/json_mode/)：JSON object 模式、提示词 JSON 示例、输出长度与空输出处理均有对应实现。

真实 API 连通、供应商账单核对、足量独立教师标签、有效端到端对照记录尚未取得。以上测试属于工程模拟传输及故障注入，不代表真实质量、实际 API 耗时或 Jev 提速收益。MR01–MR04 经修复回归前，本次模型/实验审查不记为通过。

## 第二轮独立复查

复查快照 `model_backends.py` SHA256：`387F806626DB310123657F068478E1EEE2838458E81046A3AB5AF1F4EA3E9119`。实验文件在此次读取时仍为上面的原始摘要。

命令：`python -m pytest -q -p no:cacheprovider --basetemp runtime/review-models-r2 tests/test_model_backends.py tests/test_decision_experiments.py` → **56 passed in 0.24s**。此外审查者独立重跑原始故障注入，而非只依赖实现者增加的测试。

- **MR01 关闭**：非空对象 model 返回 `failed / abstain / actual_model_missing`，实际模型保持安全字符串，30 个已知输入 token 保留，没有 ValidationError 逃逸。
- **MR02 关闭**：相同 30ms 延迟后 ReadTimeout，Jev 记录 35.2ms，Generic 记录 30.9ms；失败耗时不再为零。
- **MR03 关闭**：相同冻结输入首次 429，第二次使用 `decision_request_id(request, 2)` 成功返回 design_change，实际共 2 次传输；重复提交第二次 ID 仍返回 request_already_attempted。两次输入指纹一致；超过两次的 ID 被拒绝。重试的账本预留仍由调用方负责。
- **MR04 待复查**：原实现错误状态与正确 outcome 的矛盾尚待实验模块修复落盘。

### MR05 · 中：captured_real 缺失必要记录仍可得到候选建议

对原实验快照新增隔离反例：两个配对 validation 案例，`actual_model=""`、`request_ids=("",)`、`ModelUsage(actual_cost=0.01,currency="")`，省略 tokens、price_version 和概率分布。其它方案标志满足时，输出仍为 `candidate_for_independent_review`，`gaps=[]`，同时 `unknown_token_requests=2`。

这属于回放输入缺证据的工程反例，不是本轮真实 API 记录。标记 captured_real 不应替代可核对请求、实际模型、币种、价格、用量和结构化分布。

建议拒绝空身份及空币种；实际缺失/未知的数据保留为缺口，不给出正向候选建议；同一个 request ID 不应被复制到多个样本来计数独立调用；shadow 模式的规则控制返回应与 Jev observation 区分。已通知实现者修复。本轮最终通过状态等待 MR04/MR05 复查。

## 最终复查结论

最终模型快照 SHA256：`387F806626DB310123657F068478E1EEE2838458E81046A3AB5AF1F4EA3E9119`；实验快照 SHA256：`3EB4262550F75C99A4707D1A52B5D3297C4A027F742026E2FCBC9FD66E698310`。

`python -m pytest -q -p no:cacheprovider --basetemp runtime/review-models-final tests/test_model_backends.py tests/test_decision_experiments.py` → **61 passed in 0.24s**。

- **MR04 关闭**：原始失败但残留正确 outcome 的独立反例，现得到 `evidence_insufficient`，明确缺口为非完成评估；Jev 两条结果均计为 abstain，`misses_by_outcome={"design_change":2}`。fallback 也单独形成证据缺口，不再得到正向候选建议。
- **MR05 关闭**：空模型、rules/simulated/mock 模型身份、空/重复请求 ID、已知成本但空币种均拒绝；缺 token、价格版本或完整有效概率分布时保留 `evidence_insufficient`。审查者另发现双方省略 latency 默认零时，原先 `0 <= 0 × (1-10%)` 可误判效率达标；实现已将记录或任一尝试的零耗时列为未测量缺口，独立复现得到 `evidence_insufficient / Captured validation latency is zero or unmeasured`。
- shadow 业务控制返回带规则模型身份和 fallback，不能作为合格 captured-real Jev observation 获得正向推荐。

**本次模型与节点回放工程审查通过，MR01–MR05 均已关闭，没有剩余已确认阻断。** 结论仅绑定以上快照及离线故障注入范围。共享持久预算/调用方预留、整体服务恢复和其它产品模块由各自集成验收覆盖；外部 trace 的真实性无法由本地 schema 证明。真实连通、实际价格与性能、教师标签和端到端实验记录仍缺外部条件，保持 Jev 主流程关闭，不得把本审查改写为这些验证已完成。
