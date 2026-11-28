# 产品核心独立审查

审查者：DOCX 模块开发 subagent；不是以下核心模块作者。审查日期：2026-09-24。

范围：`product_contracts.py`、`product_store.py`、`product_rules.py`、`product_mock.py`、`product_service.py`、`web.py`、`server.py`。生产代码只读；独立复现仅写入 `runtime/review_core/`。未读取 `.env`，未连接模型供应商，未调用收费服务。复现内 `ScriptedOffline.mode='real'` 仅用本地假传输触发真实策略分支，账本货币 `XTS` 是自建工程测试标记，不代表真实模型或实际费用。

当前结论：CORE-01 至 CORE-15 及两项静态输入/提示一致性事项均已验证修复；最终供应商授权累计预算防护也已独立复验。本审查范围内没有遗留已复现阻断项。T03 屏障与并发预算测试已补充并通过。第四轮最终独立核心回归为 39 passed in 12.42s，快照和证据见文末。此结论只适用于所记录工作区快照，不代替真实模型、教师评阅或部署验收。

## 已验证修复

### CORE-01 导入保护未读取精确映射

初始 `product_service.py` SHA256 `66d838bc430956f79a2767385f21d84f3e54e0d58f2b46402158b8c3558bc471` 的 `execute` 仅用 `pointer_get` 检查保护位置。一个含图片/文本框损失的段落缺少 `/blocks/0/text` 精确映射，但该段落可仍在规范化内容里定位，不能因此声明原样保护可靠。

主 agent 增加导入单位映射检查后，`python -m runtime.review_core.repro` 结果 `core-review-ghy1kwrs/results.json` 显示 `waiting_input`、模型调用 0、明确映射不完整。此发现关闭。

### CORE-02 已知条件保护冲突和复杂路径授权不足检查过晚

初始执行流程在生成蓝图/正文后才检查显然的 45→35 分钟与精确课时保护冲突，以及整体优化缺少 `/blocks` 和 `/blueprint` 授权。相关问题能在调用前根据输入确定。

同一 `repro` 的最新结果中，两种情况均 `waiting_input`、模型调用 0。此发现关闭。

### CORE-03 父对象补丁绕过身份与原文位置不可修改约束

已复现于 `product_rules.py` SHA256 `88087e748eec4381659a38291d385f3496b4dc7ecca8aec18c97537ed9948d34`：给出 `design_change_authorized=True`，授权 `/blocks/0`，通过父对象补丁把嵌套 `block_id` 与 `source_locator` 改成伪造值，原规则只检查补丁路径本身而接受。

最新复查返回 `patch_cannot_change_identity_or_source_locator`，即设计授权不能伪造块身份与原件定位。证据 `core-review-ghy1kwrs/results.json`；此发现关闭。

### CORE-04 复杂优化全稿提案未检查实际差异的授权范围

已复现于 service `79a6df906dd2e59d4d9417c0c39720a3ef4bd7754ba9bbefac942903a83df199`、rules `abfbdaff34e23dfe327a96ff6ea11e86faa91270ee521972c87b96d120fcfa56`：历史优化仅授权 `/blocks`、`/blueprint`，本地恶意正文提案额外修改 `/assumptions/0` 与 `/source_gaps/0`，却成功提交。

主 agent 在 `content_errors` 增加真实差异范围核验后，`python -m runtime.review_core.scope_probe` 返回 `failed`、明确 `content_outside_authorization`、没有越权版本提交。新证据 `scope-j5e3a5ys/results.json`，rules SHA256 `c0fdfdb99ca6a943dd000f90f9882cb4b27ceae6657ea5cb2c5340a86990ec40`。此发现关闭。

### CORE-05 恢复已保存修订时回退初稿并重复消费轮次

已复现于 service `e3afcb42ea724140f34c7d9b41db4b050e38d89ccca02e89afa0bb94602b7d35`、store `853d683eacf1c87df154aa903a07c7964f506887036664d50e107863910b19b9`。初稿经过一次修订并保存第二稿及报告后模拟租约过期，恢复重放初始候选，重复消耗已完成轮次，最终 `stopped/revision_limit`；数据库 head 仍是第二稿，但交付反而回到初稿。

主 agent 增加最新候选恢复与幂等修订键后，`python -m runtime.review_core.recovery_probe` 保持 `completed/requirements_satisfied`，恢复前后交付均同一第二稿，调用数 7→7，修订数 1→1。证据 `recovery-3lj79i00/results.json`。此发现关闭。

### CORE-06 过期 worker 可发布旧交付

已复现于 store `21276a351196a203f7e4c30fd642054c33431cde3f30a58bb841855f24e1fb65`：新 lease 已提交并交付第二稿，旧 worker 的 `finish` 返回 False，但原服务忽略结果，并按当前终态继续保存旧稿交付。`save_delivery` 未核对 head，使交付回到第一稿。

主 agent 检查 `finish` 结果且在交付保存时核对当前 head 后，`python -m runtime.review_core.fence_probe` 明确拒绝 `RunClosed`，旧 finish 为 False，交付前后保持第二稿。证据 `fence-9op1o8f_/results.json`，store SHA256 `f6e42ab9f6c557c0348edc2ad5e75f90b03ceade4b2c8ad4864e73acb0c9b833`。此发现关闭。

### CORE-07 终态提交与交付保存之间中断无法恢复

复现命令：`python -m runtime.review_core.finalization_probe`。

绑定 service SHA256 `79a6df906dd2e59d4d9417c0c39720a3ef4bd7754ba9bbefac942903a83df199`、store SHA256 `f6e42ab9f6c557c0348edc2ad5e75f90b03ceade4b2c8ad4864e73acb0c9b833`。在 `execute` 已 `finish` 写入终态后、`save_delivery` 首次持久化前注入中断，重启新服务调用恢复、再次 execute 与 export。

观察结果：运行 `completed`，已保存版本 1 个，但 `delivery=null`、`exports=[]`、恢复数 0；导出重试报“尚无冻结的交付快照”。`recover_expired` 只处理 running 状态，execute 也不能重新获取 completed 任务，因此单独重试文件无法修复。

影响：关闭进程或崩溃发生在该窗口时，可用正文和报告已经保存却无法形成可下载交付；再次生成会不必要地消耗调用预算。需要可幂等恢复终结阶段或将终态与快照持久化合并为事务，并能从原有冻结稿与绑定报告完成独立导出。不能靠重新生成正文恢复。

原始证据：`runtime/review_core/finalize-urik7i9w/results.json`。

主 agent 增加 `recover_delivery` 后，复查 `runtime/review_core/finalize-7ozfnkm5/results.json` 显示恢复原已保存版本与绑定报告，JSON、Markdown、DOCX 三格式均成功；export 重试不再报错。恢复只读取数据库稿件与报告，没有模型生成步骤。复查绑定 service SHA256 `8dd6fb50e7e3470a2d5e98ab09467681d024b9b6dfd982a04bc8c251fd979782`，store SHA256 仍为 `f6e42ab9f6c557c0348edc2ad5e75f90b03ceade4b2c8ad4864e73acb0c9b833`。此发现关闭。

## 其他核验与局限

- `python -m pytest tests/test_product_workflow.py tests/test_product_api.py -q`：16 passed in 7.70s。涵盖取消后不提交、旧 token 被拒、未知使用量保留预留、任务与项目预算、恢复、两测试身份的任务/版本/原件/导出/修改/删除隔离、备份恢复、导出单格式失败与重试。
- T03 证据缺口已关闭：新增 `test_review_concurrency_with_controlled_barrier` 使用两个 `asyncio.Event` 控制分支进入与释放；`test_budget_race_reserves_once` 使用 `threading.Barrier` 同步两个线程争抢同一额度，只有一个预留成功。`python -m pytest tests/test_product_safety.py -q`：7 passed in 1.95s；其中 DeepSeek 全链路使用 `httpx.MockTransport` 与 XTS 假账本，无真实网络或费用。
- 独立期限探针使用 0.18 秒延迟假后端与 0.03 秒 active timeout。最新流程及时停止，没有等待整段提供方延迟；wall time 包含本地数据库与终结开销，未把极短耗时断言当可靠 SLA。
- 审查未声称教师认可、学科事实、真实供应商费用或生产部署已验证。DOCX 视觉门禁另见 `docx-support.md`；本审查者不独立审查自己编写的 DOCX 模块。
- 原始证据 JSON 含完整文件哈希、实际版本号和状态。若后续生产模块改变，必须重新执行相关复现，不能沿用旧快照的“关闭”结论。

## 新增扩展定点审查

本轮新增只读范围：`product_extensions.py`、`product_nodes.py`、`TaskSpec.design_tradeoffs`、`SegmentProposal`、`ProductNodeResult`，以及 service 的 `_design`、`_expand` 和检索接入。默认关闭、候选最多 2 个、片段完整绑定共享蓝图及最终单次提交的基本边界已核对。

### CORE-08 片段并发不遵守任务 concurrency

`python -m runtime.review_core.extensions_probe` 使用屏障型本地 provider，在 `ProductConfig(concurrency=1, segmented_expansion=True)` 下观察到 2 个片段同时进入 provider。`_expand` 只使用服务全局 2 个信号量，没有使用任务配置的并发数。

结果 `extensions-t5nz0i3o/results.json`：configured=1、observed_max=2、任务 completed。绑定 service SHA256 `ee2da99e50a36054525a819ad7fcf7f1dd77a2363465da5907eb36b6cc3470bb`。应让片段调用也受任务并发限制。

已复查关闭：主 agent 加入任务信号量，`extensions-fkek0502/results.json` 与 `extensions-g7wbbmar/results.json` 中 configured=1、observed_max=1。绑定 service SHA256 `a5bbed77a24a7a2298318e5ed0bd9e03b8653a54cb30cf336545032d72fe35d1`。

### CORE-09 首片段失败时仍有未收束的兄弟请求

同一 probe：第一片段返回错误课时绑定，第二片段在受控事件上保持运行。`execute` 已 failed 返回，但 provider active=1，第二个片段账本仍为 sent，且没有取消。

原因：`asyncio.gather` 默认首异常返回，不负责取消或等待其它已启动片段；外层任务终结后仍遗留请求。应在异常/取消路径取消并 await 所有已启动子任务，保留未知费用与既有预留，然后再终结任务。没有观察到越权内容提交，但当前终态不能代表所有子调用已收束。绑定证据同 CORE-08。

已复查关闭：同组最新探针在外层返回时 active_provider_calls=0、second_cancelled=True，没有 sent 子调用遗留。无法确认费用的请求留为 unknown；模拟调用后续可按已知零费用结算。没有部分片段提交。

### CORE-10 检索超时未受剩余 active_timeout 约束

同一 probe：active_timeout=0.04 秒、本地假检索等待 0.25 秒，检索仍完整返回，之后任务才 stopped；provider.finished=True、cancelled=False、总时长约 0.269 秒。检索 wait_for 仅取 min(10, request_timeout)，遗漏剩余有效时限。

应与模型调用共用剩余有效期限；检索结果一旦冻结也应在中断恢复时复用，避免重新查询改变同一运行的来源上下文。当前探针只证明时限缺陷，未使用任何外部或收费检索。绑定证据同 CORE-08。

已复查关闭：检索在剩余 active_timeout 截止后被取消，retriever_finished=False、retriever_cancelled=True；0.25 秒检索没有完整执行。新增计数检索器的恢复探针确认 retrieval_calls 始终为 1，恢复前后模型调用 5→5，任务 completed。证据 `extensions-g7wbbmar/results.json`。

### CORE-11 被拒绝的评审仍记录 completed 与完整 coverage

`python -m runtime.review_core.node_coverage_probe` 使用结构合法但 version_id 为 unrelated-version 的本地评审响应。`_review` 正确拒绝，因此报告保存数为 0，任务 check_status=incomplete；但 `_call` 在后续绑定校验前已记录两条 `ProductNodeResult(execution_status='completed')`，coverage 共声称分派的 14 条规则，payload 版本与 base_version_id 明确不同。

这不会绕过当前最终放行，但违反节点记录的“完整校验及精确绑定”成功约定，可能误导回放和独立覆盖分析。带评审 coverage 的结果应在绑定、覆盖及适用性校验成功后才生成；失败时记录不带 coverage 的 failed 结果。

结果 `node-coverage-ve08umbg/results.json`，service SHA256 `34a391f104072886a7dff09cca8565e0a94a19c4801dac981c3ddd8068995ab6`。

已复查关闭：service SHA256 `a5bbed77a24a7a2298318e5ed0bd9e03b8653a54cb30cf336545032d72fe35d1` 将 schema 执行记录的 coverage 置空，仅在评审绑定、适用性及报告持久化成功后记录 review_completed 的覆盖。`node-coverage-6gh66iba/results.json` 显示错版本报告仍为 0、check=incomplete、虚假带覆盖结果为 0。

### 补充静态事项

`extensions-n6h756j1/results.json` 绑定 service SHA256 `aff5de4127b0d8f76db0fbf0fa6f180c3cdea53268eb5bf9c89f4f13e9b14604`：

- 分段真实请求的 output_schema.title 是 SegmentProposal，但 instructions 仍包含“输出 DraftProposal”，未指定 SegmentProposal。未进行真实模型试验，不能声称供应商会失败；已经指出此确定的提示/schema矛盾，建议消除以免产生可避免的结构修复调用。
- `design_candidates=2` 配合 `design_tradeoffs=('', ' ')` 仍可创建任务。§3.3要求有实质取舍才增加候选调用；空白或重复取舍可以在收费前直接拒绝，并给出合理输入边界。这不要求机器判断专业取舍，只校验显然缺失的输入。该 probe 只创建任务，没有执行该无效双候选请求。

这两项已复查关闭：`extensions-br69r958/results.json` 显示分段 schema 为 SegmentProposal，提示明确要求 SegmentProposal 且不再包含 DraftProposal；空白取舍在创建时抛 ValidationError。最新 TaskSpec 同时拒绝重复、超过 2 项和每项超过 4000 字符的取舍。绑定 service SHA256 `ef285f56f242c23a5275a2412864f4126cd4d4ae813e61e8e84d48b2ec05c577`。

## 第三轮增量审查

范围为新增意见分组、定向验证、未覆盖报告、规则包替换、推荐版本门禁、冻结提供方模式恢复、删除后迟到结算。`python -m pytest tests/test_product_safety.py -q`：12 passed in 3.86s。

既有恢复与扩展探针复跑仍通过：`recovery-usz25ss8` 保持第二稿与 7 次调用；`extensions-br69r958` 保持配置并发、片段取消、检索期限与冻结检索复用；`node-coverage-qhyyc4gm` 仍不声明无效评审的覆盖。

### CORE-12 冻结规则已保存却仍依赖实时注册表终结恢复

`python -m runtime.review_core.incremental_probe` 自注册 rules_version=2.1，运行完成，数据库已保存完整 configuration_frozen.rules；模拟终结窗口丢失 delivery/exports 后，以默认新 ProductService 重启恢复。

结果：`recover_delivery` 调用当前 registry.resolve(config)，因新进程没有重新注入 2.1 注册表而抛 ValueError“教学配置、规则或提示词版本未注册”；delivery 仍不存在，模型调用保持 4。冻结资料充足却无法完成无模型终结。应优先使用已冻结规则包核对覆盖；恢复既有产物不能要求旧规则代码仍注册在新进程。

证据 `incremental-bjqd76r_/results.json`、`incremental-gi1d8aa7/results.json`；service SHA256 `ef285f56f242c23a5275a2412864f4126cd4d4ae813e61e8e84d48b2ec05c577`，rules SHA256 `e0292eba30a00695aed5853382db746934efa7f61fb1c9efef0474b935e948f1`。

已复查关闭：`incremental-layj2rk_/results.json` 显示新进程未注册 2.1 也能使用冻结规则恢复交付，error=null、delivery_exists=True、模型调用保持 4。缺少冻结规则时仅能降级为 incomplete，不从当前规则推断历史通过。绑定 service SHA256 `c635abe647dd8fbed034a86d6bb9aa1febb23e037c968769297b69c01ad8a71d`。

### CORE-13 祖先与子孙范围的相互矛盾意见未进入冲突验证

同一 probe：一项意见作用于 `/blocks/0`，要求删除本活动提问；另一项作用于 `/blocks/0/question`，要求完整保留原提问。`opinion_groups` 只按完全相同 target_paths 元组分组，结果是两组、conflicts=0，因此服务的 targeted_validation 检测不会处理这组显然重叠且相反的意见。

应把相互覆盖的 JSON pointer 范围纳入分组/冲突判断，避免通过父路径与子路径不同绕过有界定向验证。当前探针证明分组缺陷，并未宣称真实模型会接受哪条错误修改。证据和绑定快照同 CORE-12。

已复查关闭：相同最新 probe 中 group_count=1、conflict_groups=1，祖先/子孙范围的反向建议进入同一冲突组。正式测试还验证跨多个 target_paths 的传递合并，以及 `/blocks/1` 不错误碰撞 `/blocks/10`。绑定 rules SHA256 `c1352f3ab60e22a44cd8ff487110aca8c2f100b34d9a7267fae9abc476bf3de2`。

### 本轮通过项

- 相同范围相反建议在正式测试中只触发一次 targeted_validation，并在无法确定后等待补充，不调用 patch、不推荐版本。
- `uncovered` 非空阻断 checks_satisfied；失败或缺覆盖不因为已有 satisfied 条目而通过。
- `incremental-gi1d8aa7/results.json` 使用本地假真实模式 provider，先生成符合工程脚本的推荐稿，再删除该稿一份报告并换成默认提供方集合恢复。恢复仍保持冻结 model_mode=real，任务与交付的检查状态均降为 incomplete，recommended_version_id=null，调用 7→7；不冒称进行了真实语义验证。
- 删除后的迟到结算正式测试保留已知金额，response 保持 NULL，没有恢复已删除教学内容。
- 最终本轮独立复跑 `python -m pytest tests/test_product_safety.py -q`：**18 passed in 6.86s**。主 agent 已将 CORE-08 至 CORE-11、冻结规则恢复和重叠范围分组加入永久测试。
- `extensions-yjrdl3j2/results.json` 再次确认片段并发与子请求收束、SegmentProposal 提示、无效取舍前置拒绝、检索取消及恢复不重新检索。检索耗尽有效时限现在明确归类为 stopped/active_timeout；不会完成超出额度的延迟检索。

## 第四轮最终核心增量审查

日期：2026-09-25。审查者：原生独立审查 subagent `/root/final_core_review`，未编写被审生产代码；本轮仅修改本审查文档和 `runtime/review_core/` 复现证据。沿用前三轮历史发现与关闭证据，本轮重新读取核心变更并执行本地测试。未读取 `.env`，未连接真实供应商，未发生真实费用。

### CORE-14 在途调用取消后缺少节点终态

前轮已发现：请求发出后调用 `store.cancel`，提供方正常返回并结算，后续 `guard` 抛出 `RunClosed`，当时此分支没有记录 `ProductNodeResult`。作者已在该分支记录 `cancelled/run_closed`，保留原请求 attempt_id、usage 和 actual_model；结算后触发资源限额则记录 `failed/budget_exceeded`。

独立复跑 `python -m runtime.review_core.audit_probe`：证据 `audit-vd7seru9/results.json` 中 status=cancelled、model_call_count=1、ledger_state=succeeded，且只有一条 cancelled 节点结果。账本 succeeded 表示响应已结算，节点 cancelled 表示未获准继续提交，两者含义不同。

永久测试 `test_cancel_after_send_records_result_without_committing` 的取消及取消后删除两个参数均通过：未提交版本；未删除时保留原 attempt_id、已知零费用和实际模型信息；删除时 run 不存在、events 为空、迟到 response 为 NULL。`finish` 对已删除任务返回 False，服务终结读到任务缺失直接返回，事件插入以同条 SQL 的 run 存在条件为门禁。

### CORE-15 删除与导出竞争写回正文

`ProductService.export` 先读取冻结快照，再渲染并调用 `ProductStore.export_result`。独立复现在 `render_json` 包装器中执行原 `store.delete`，再继续原渲染，确定性模拟另一 API 线程在该窗口完成 DELETE；未改变生产实现。

`runtime/review_core/delete-export-kgawc_l4/results.json`：run_exists=False，但 `p_exports` 被重新写入 19623 字节 succeeded JSON，包含本次自造的删除标记。模型调用保持 4→4。虽然资源 API 仍因任务不存在而拒绝下载，数据库已经恢复正文，违反删除语义。复现绑定 service SHA256 `173029ee5237ab8b3ce27b5df63b213e80145541be6498353a396bac6cf2fca3`、store SHA256 `eca376384df24f4641143ad0580e22f44d6cc7f0bf45ea2adf3792bbb95e8337`。

可复跑命令：`python -m runtime.review_core.delete_export_probe`。已通知作者在导出写入时原子检查任务及交付存在，并使 `save_delivery` 的存在/版本校验与写入成为同一写事务。关联 `workset` 写入也需要存在门禁，避免删除后孤儿元数据。

已复查关闭：作者为 `export_result` 加入写事务及 run/delivery 关联存在门禁；`save_delivery`、`workset` 与 `confirm` 也将检查和写入放入同一写事务，服务在交付已被删除时结束导出。独立证据 `delete-export-ftkzm6dy/results.json` 及最终预算增量后的 `delete-export-2iun8nj2/results.json` 均为 run_exists=False、orphan_exports=[]、export_error=null、calls 4→4。新增永久测试还核对全部正文相关表为空、账本 response 全部为空，迟到 export 返回 False，迟到 delivery/workset 写入抛 RunClosed。该问题未通过额外模型调用修复。

### 本轮独立复验结果

- `python -m pytest tests/test_product_safety.py tests/test_product_workflow.py tests/test_product_api.py -q`：**37 passed in 11.04s**。包含取消/删除迟到响应、修订回归、访问隔离、授权提交、原子预算及恢复测试。
- `python -m runtime.review_core.incremental_probe`：`incremental-olpg0d94/results.json`。冻结 2.1 规则恢复无需重新注册，保持 4 次调用；重叠路径冲突合并为一组；缺报告恢复降为 incomplete，推荐为 null，调用 7→7。
- `python -m runtime.review_core.extensions_probe`：`extensions-8v7cmkma/results.json`。并发 1 实测最大 1；失败片段返回时 active=0，兄弟请求已取消；检索有效时限到达后 stopped，检索被取消；恢复检索计数 1、调用 5→5；SegmentProposal 提示与 schema 一致。
- `python -m runtime.review_core.result_audit_probe`：`result-audit-quqdby8q/results.json`。修复问题分别记录 verified_fixed / unresolved；原通过条目变 unknown 后进入 unverified_previous。此 unknown 样例明确非阻断，不将其误述为必然阻断全部交付；阻断和推荐门禁由完整报告汇合决定。
- 相同 result audit 确认恢复时 calls 7→7、node_results 7→7、unique_attempts=7，出现两条 saved_result_reused 但无新 attempt；全部已完成请求有 usage 和 provenance。已结算响应后人工耗尽有效时限，保留 .001 XTS 假账本及 actual_model，节点 failed/budget_exceeded、任务 stopped/active_timeout、1 次调用、0 个版本。
- 静态核对 ProductNodeRegistry：所有 19 个逻辑节点均声明上游依赖，唯一入口 N00 为空；N41 依赖提案 N40 与硬条件 N42，N60 汇合两个评审分支，N80 依赖提交、评审汇合及停止决策。合并调用仍声明各逻辑节点。ProductNodeResult 定义 usage/provenance/findings，失败覆盖受 schema 禁止；当前 schema 调用记录 findings/coverage 默认为空，实质评审证据保留在绑定的 ReviewReport 与 review_completed 事件中，不据空字段额外宣称语义通过。

本轮以上初次复验结果绑定 service `173029ee5237ab8b3ce27b5df63b213e80145541be6498353a396bac6cf2fca3`、store `eca376384df24f4641143ad0580e22f44d6cc7f0bf45ea2adf3792bbb95e8337`、contracts `cdbbdeeb70a462c1aab036126a693fc4a66df5f81bd91edab2604f513eeedf8e`、nodes `0b13c54ac6b9feaf1cd3a521a44412f3dc1bf96aad11bb6163aaef59fb77b547`。最终修复快照使用以下重新执行的结果，不沿用旧 store 的结论。

### 最终供应商预算增量与关闭证据

作者自查指出项目价格配置可能大于 `ProviderSettings` 的显式供应商授权额度，本审查者独立核对最终实现：构造器校验项目预算有限值；创建真实任务前检查价格币种、项目上限不超过供应商授权金额、资料范围一致；每次预留按项目上限与供应商授权金额的较小值执行。未将离线 XTS 测试宣称为真实消费。

永久测试 `test_project_budget_cannot_exceed_explicit_supplier_authorization` 独立通过：授权 100 时项目预算 101 在创建前拒绝，provider requests=0、任务记录=0；已有 100 的自造历史账本后，把运行时项目上限改成 1000，仍在预留阶段拒绝额外请求，requests=0、账本仍仅原 1 条。

最终执行 `python -m pytest tests/test_product_safety.py tests/test_product_workflow.py tests/test_product_api.py -q`：**39 passed in 12.42s**。其中安全测试 23 项，包含取消/删除、导出删除竞争、回归记录与供应商授权上限。最终八项独立探针均 exit_code=0，证据如下：

- `python -m runtime.review_core.audit_probe` → `audit-bef2q90q/results.json`：取消后 1 次调用、原 attempt 的 cancelled 节点。
- `python -m runtime.review_core.delete_export_probe` → `delete-export-2iun8nj2/results.json`：删除不恢复正文或导出，调用 4→4。
- `python -m runtime.review_core.result_audit_probe` → `result-audit-4_4owfj3/results.json`：问题状态、未知记录、原 attempt 复用、使用量与实际模型保留。
- `python -m runtime.review_core.incremental_probe` → `incremental-wwab0uwh/results.json`：冻结规则恢复、重叠意见汇合与缺报告推荐降级保持正确。
- `python -m runtime.review_core.extensions_probe` → `extensions-rv6_maar/results.json`：并发、片段取消、检索期限、冻结检索复用及提示契约保持正确。
- `python -m runtime.review_core.fence_probe` → `fence-8viqq_va/results.json`：旧 finish=False，旧 delivery 被 RunClosed 拒绝，head 和交付不变。
- `python -m runtime.review_core.finalization_probe` → `finalize-0swkr3ue/results.json`：原有 1 个版本恢复交付，JSON/Markdown/DOCX 均导出成功，重试无错误。
- `python -m runtime.review_core.scope_probe` → `scope-kmmgab_g/results.json`：未授权的 assumptions/source_gaps 改动被拒绝，越权提交列表为空。

最终 NodeSpec 图另作程序检查：19 个节点、所有依赖目标存在、无环、仅 N00 无上游。完整文件 SHA256、测试命令与探针索引保存于 `runtime/review_core/final-core-review-20260925.json`；终结相关三探针命令结果另存 `runtime/review_core/final-finalization-probes-20260925.json`。

最终生产核心绑定：

- `product_service.py`：`7283dd47487c6484596040994ca3850a84c755eab5592d252701c07a6cd9e100`
- `product_store.py`：`1e0ead244b0ca3f54fbd182edcdcdff5443559fb9b8600399e1b6d02e090292d`
- `product_contracts.py`：`cdbbdeeb70a462c1aab036126a693fc4a66df5f81bd91edab2604f513eeedf8e`
- `product_nodes.py`：`0b13c54ac6b9feaf1cd3a521a44412f3dc1bf96aad11bb6163aaef59fb77b547`
- `product_rules.py`：`c1352f3ab60e22a44cd8ff487110aca8c2f100b34d9a7267fae9abc476bf3de2`

第四轮审查已闭环：未发现上述最终快照的新计费、越权提交或删除正文恢复缺陷。该表述仅涵盖已执行的独立工程探针和测试；本审查者未复做 DOCX 视觉验收、浏览器验收、真实供应商实验或教学正确性验证。
