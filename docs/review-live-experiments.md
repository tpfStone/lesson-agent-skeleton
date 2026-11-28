# 真实对照采集入口独立审查

审查日期：2026-09-24。审查者为原生 subagent `baseline_audit`，不是 `live_experiments.py`、模型适配器或比较器作者。生产代码只读；下列请求均由 `httpx.MockTransport` 或构造的离线回放提供，真实供应商请求为 0。本审查不验证真实模型可用性、专业标注正确性、费用账单或教学效果。

## 范围与初次复跑

读取 `lesson_agent/live_experiments.py`、`tests/test_live_experiments.py`、共享 `ProductStore.reserve/settle`、适配器的许可与 shadow 逻辑及 `compare_replay`。独立命令：

```powershell
python -m pytest -q -p no:cacheprovider --basetemp runtime/review-live-tests tests/test_live_experiments.py tests/test_model_backends.py tests/test_decision_experiments.py
```

初次结果 `83 passed in 1.35s`。初次快照：

- `live_experiments.py`：`69AD0F53696A2AE01974A4B9D5F2B85574048BD65ABB394BB186D6AAEB20F130`
- `tests/test_live_experiments.py`：`F54A3946E4B79A037DF6392A9924BBCC00737AD3EBF42ADA1FC52C630568A127`

默认 CLI 不读传入的环境文件，也不创建收费任务。付费采集要求显式执行开关和案例/价格/环境文件；两后端均检查启用、供应商白名单、资料范围、凭据、币种和正数上限。范围是操作人明确授权的字符串及所选择案例，程序不会自动判断文档是否实际获准；使用者仍需选择授权资料。

独立实际执行 `python -m lesson_agent.live_experiments --env-file runtime/does-not-exist-review.env --db runtime/review-live-dry.sqlite3 --output runtime/review-live-dry.json`，返回 0，输出 `dry_run_no_network; 0 requests`；报告 `run_id=null`、`execution_status=not_started`。没有创建或读取该不存在的环境文件。

请求预留在发送前持久化，provider permit ID 与全局 ledger ID 有明确映射。两后端可有相同语义请求 ID，但 ledger ID 区分后端和实验。该 ID 是适配器内部身份，文档没有冒称供应商 HTTP request ID。shadow 保存的是 Jev `observations`，不是返回给业务的规则决定。注入 HTTP transport 的证据强制标为 simulated。

同实验 ID 只返回持久证据，不自动重发；未知费用保留预留，已知格式失败最多两次，每次有用量与时延。取消、超时、部分结果、回放证据不足均有实际测试。

## LR01：跨币种未知状态检查与预留之间存在竞态 — 已关闭

初版先调用 `_unknown_exists()`，随后另开事务 `reserve()`。共享账本只在该币种检查 unknown，因此查询后其他币种变为 unknown 时仍可能发送新请求。

独立复现采用两个有效的任务租约：先给背景任务预留 USD 请求，保持 sent；采集任务完成 generic USD 请求。在 Jev CNY 的全局 hint 查询之后、预算预留之前，使背景 USD 请求经 `settle(None, error="response_lost")` 变为 unknown。初版结果是发送 2 次、`reason=collection_complete`、`global_unknown=True`，背景未知预留 0.01 USD。没有将已结算状态非法改回 unknown，也没有外部请求。

修复由主 agent 与模块作者完成：`ProductStore.reserve(..., global_unknown_guard=True)` 在同一个 `BEGIN IMMEDIATE` 中检查全币种 unknown 及失效租约 sent，然后进行预算预留；采集入口显式传入该选项。新增独立连接/线程事件门回归覆盖同一时序，CNY 不发送，返回 `unknown_usage_requires_reconciliation`。

复查命令：`python -m pytest -q -p no:cacheprovider --basetemp runtime/review-live-fix tests/test_live_experiments.py`，实际 `23 passed in 1.19s`。代码核对确认阻断在原子事务内，不只是增加第二次非原子查询。

## LR02：共同缺失的验证案例未阻断正向建议 — 已关闭

初版比较器只要求 generic/Jev 已返回的验证案例集合相等，没有要求覆盖冻结验证集。独立构造 4 个 validation 案例，仅给前 2 个案例提供双方完整记录；最低样本设 2，其他计划与证据门槛完整。实际输出 `candidate_for_independent_review`，`gaps=[]`。这是构造离线边界探针，不是真实证据。

因此采集被预算或中断截断后，只完成双方共同前缀也可能绕过完整性门槛，偏选简单或快速案例。已要求作者将冻结 validation 全集覆盖设为额外门槛，并让 live 输出对非完成任务或未结算账本显式保留缺口。最低样本数不能替代已冻结工作集的完整性。

作者已修复：比较器将双方集合分别与冻结 validation 全集核对，输出 `validation_coverage.expected_case_ids/missing_by_backend`；live `_output` 对状态不是 completed，或共享账本存在 unknown/过期 sent，强制 `evidence_insufficient` 并增加对应缺口。

独立重跑原 4 案例/2 完成案例探针，现返回 `evidence_insufficient`，双方均明确缺失 `probe-case-2`、`probe-case-3`，且存在冻结集未完成说明。新增测试先证明完整构造轨迹可以到达候选门槛，再分别注入 stopped 与 unknown ledger，两个输出均降为证据不足。构造轨迹仅用于证明门槛逻辑，采集器的 MockTransport 仍标 simulated，没有包装为实际真实调用。

## 最终复查与范围结论

```powershell
python -m pytest -q -p no:cacheprovider --basetemp runtime/review-live-final tests/test_live_experiments.py tests/test_model_backends.py tests/test_decision_experiments.py
```

独立实际结果：`87 passed in 1.65s`。最后审查快照 SHA-256：

- `lesson_agent/live_experiments.py`：`BF911061646ADE975696670457DB4BA1991D394C5073B877C64DFAC83B02C677`
- `tests/test_live_experiments.py`：`911E56CA44229A08A58C572D531C4DB38FA165F899B18B54F756BA67002A3A79`
- `lesson_agent/product_store.py`：`3DF4353DFA5234EFEA45D2C4E8971AC9FA4DCAF1CA7DE7CEF102C08C4C7CEC1A`
- `lesson_agent/decision_experiments.py`：`8C4C9FF4C65BFEBBEC3B67E66D02338504E81DDEEC8BEE13E80F407C36ED9E2E`
- `tests/test_decision_experiments.py`：`7132ED345504FADC689CCC8FD05E43D9465F784E1484675A12AAA0863996598D`

LR01/LR02 均关闭。上述快照内采集入口与比较增量通过独立离线工程审查，没有遗留已知阻断；不沿用此前比较器哈希冒充变更后的审查。

## M4 文档事实核对

最新 `docs/acceptance-v2.md` 中 A01–A16/T01–T14 与总规格对应，A16 目标教师试用明确整项未完成；真实语义/供应商费用/专业标签/Word 逐页版式缺口保留。`scripts/browser_smoke.py` 与 `runtime/browser/ui-evidence.json`、三个 PNG 对应基础登录、新建、后台完成、刷新同任务、状态提示、桌面/移动宽度和退出令牌检查；没有据此认定全部浏览器交互或教师使用验证完成。

`docs/operations.md` 的服务端 CLI、显式加载配置、Python 最低版本、备份与新目标恢复命令与代码一致。可选浏览器复跑脚本额外需要 `websockets`，它不是默认 dev 依赖，已通知主 agent 在文档说明。实施台账的中期数量/阶段、验收开头旧的“最终运行中”文本需在最终回归后更新，不能沿用过期数字。本审查不修改主 agent 所有的台账和验收文件。

最终结论：此模块离线工程审查通过。真实采集仍未执行，供应商、费用、教师和真实端到端证据的缺口未关闭。
