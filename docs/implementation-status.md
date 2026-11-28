# 实施台账

更新：2026-09-25。依据《教案系统_Codex开发总规格.md》持续实施 M0–M4。当前交付可本地运行的 v2 工程系统；真实模型、教学专业与 Word 版式验证未完成，不能宣布完整教师试点验收通过。

## 基线与工作区

- 仓库 lesson-agent-skeleton，基线 HEAD `e4d80f3`，分支 main；未发现适用 AGENTS.md。Windows / Python 3.13.7。
- 开始时已有 .gitignore、README.md 修改，以及 .env.example、docs/environment.md、总规格未跟踪文件。用户内容已保留；没有重置、提交或推送。
- 原始 45 项测试实际通过（58.29 秒）。v1 CLI 和旧表保留；新产品使用 schema_version=2、p_ 表，不把旧 mock 报告迁成新检查通过。
- 未读取 .env、未打印供应商密钥、未使用已搁置 ZIP、未发收费请求。DeepSeek 是首个真实适配后端；Jev 兼容官方及既定 Gateway，主流程 off。

## 阶段

- M0 工程完成：核对代码、约定、初始改动与真实测试；冻结共享 v2 契约和模块边界。
- M1 工程实现完成：标准蓝图→程序校验→正文→两组并发四维评审，14 条版本规则；受限补丁、意见分组/冲突验证、有界修订及回归记录。DeepSeek 的成功和失败以 HTTP MockTransport 验证，真实联调待授权。
- M1.5 工程实现及独立审查完成：规则/通用模型/Jev 接口、off/shadow/白名单、冻结分组回放与受预算采集 CLI。证据不足禁止启用建议，没有真实提速结论。
- M2 工程实现完成：普通/局部/复杂共用提交器；指定历史分叉、三类保护、条件变更与续跑、DOCX 导入及三格式导出。可选两候选/分段/已提供来源检索默认关闭，有可运行样例。DOCX 视觉待环境。
- M3 工程实现完成：教师 Web、本地令牌、后台队列/租约、幂等、取消、崩溃恢复、双身份隔离、删除与备份恢复。本地 HTTP 和隔离 Chrome 实际验证；不公开部署。
- M4 离线工程验收完成：全量220项、24工程场景、13浏览器检查、安装包验证通过；独立审查发现均修复并复验。外部真实模型、教师和Word版式验证保持开放。

## 分工与独立审查

- 主 agent：共享契约、规则、存储、统一编排、API、集成修复与最终验收。
- baseline_audit：基线、Web、工程案例；非作者审查模型及真实采集工具。
- model_adapters：模型/决策/回放/采集；非作者审查 DOCX/UI 和案例工具。
- document_io：DOCX；非作者审查核心 CORE-01–13。中断后 final_core_review 接续核心审计，browser_finish 完成扩展浏览器验证。
- [核心](review-core.md)、[模型](review-models.md)、[DOCX/UI](review-io-ui.md)、[采集](review-live-experiments.md)、[评测](review-evaluation.md)审查记录包含触发、影响、快照哈希、复现与关闭证据；实质变更均复查受影响部分。

已修并有回归：父对象补丁伪造 ID/定位、全稿越权、精确映射缺失、条件保护冲突、恢复回退/重复修订、旧 worker 覆盖交付、终态快照中断、自定义规则重启恢复、片段并发/兄弟取消、检索截止与冻结、错误报告虚假覆盖、重叠意见冲突；模型错误字段/失败耗时/重试 ID/无效实验建议；DOCX CR 与包裹行；实验跨币种未知预算竞争、验证全集缺项及相同输入错误分组。

最后审计修复已复验：在途响应结算后失去执行权，记录原 attempt 的 cancelled 终态及已知用量；取消后删除不恢复内容或晚到事件；删除与导出、交付、工作集合及教师确认交错时用事务防止内容重现。另补主流程项目总预算不得高于供应商明确授权，运行时改高项目额度也不能越过授权。永久安全测试23项通过，非作者核心/API/主流程复验39项通过。

## 验证和产物

- 最终全量：220 passed，0失败/错误/跳过，77.08秒；命令 `python -m pytest -q --junitxml=runtime/test-results-v2.xml`，证据 runtime/test-results-v2.xml。
- 构成：模型/决策/采集87项、DOCX44项、原始45项、主流程12项、API4项、案例工具5项、安全23项。HTTP MockTransport 不是真实供应商证据。
- `python -m lesson_agent.product_evaluation --output runtime/acceptance-v2`：24/24 场景和配对通过，27 任务、66 模拟调用、费用 0、外部请求 0。保存配置、分组、代码哈希、输入和轨迹。
- 配对标准/单次生成：相同输入、规则、预算，4/3 次模拟调用，两侧保留14条评审；只证明调用结构，不能推出真实速度和质量等效。
- `python -m lesson_agent.decision_experiments --output runtime/acceptance-v2/jev-replay.json`：evidence_insufficient，Jev 不启用。
- `python -m lesson_agent.live_experiments --output runtime/acceptance-v2/live-dry-run.json`：dry_run_no_network，0 请求。
- `python -m examples.extensions_v2`：扩展完成，检查 incomplete，明确模拟。
- 浏览器最终13项检查、5个任务、10张截图，38个页面HTTP请求均本机、18次mock调用、费用0、控制台异常0。记录空字段、三格式下载/SHA、旧版本单字段优化、DOCX回传优化、多课时复杂任务；主agent查看composer/result/upload-parsing/mobile四张代表截图，无重叠或截断问题。证据 runtime/browser/ui-evidence.json；8001/9223进程已回收。
- wheel 0.2.0 构建并隔离安装验证通过：35个代码/资源文件与源码一致，不含.env；安装后标准流程4次mock调用、三格式导出、网页静态资源及登录校验通过。产物 runtime/dist/lesson_agent_skeleton-0.2.0-py3-none-any.whl，SHA256 `7fd5c4145e297406a45e16d59bf58db458f999e5bf6080ea49148693cf8ebc49`；安装证据 runtime/packagecheck-final/installed-smoke.json。
- compileall及git diff --check通过。runtime/为忽略的本地证据，克隆后按README命令生成。
- 最终汇总索引：runtime/final-acceptance.json，绑定测试、案例、浏览器、安装包及生产/审查文件哈希；由主agent实际核对生成。

## 外部缺口及影响

- **真实模型**：缺明确的资料范围、服务端配置可用性、金额/币种授权。未发 DeepSeek/Jev 请求，不能判定实际可用性、费用、延迟、准确性与收益；只有密钥也不自动收费。
- **教学与教师**：缺首发学科/学段、专业材料、独立标签及教师反馈。规则和24场景为实验/工程合成资料；24场景不等于24份独立专业原件。A16实际教师试用未完成。
- **DOCX 版式**：受管理 LibreOffice/Poppler 渲染运行时不可用，未完成逐页视觉验收。OOXML/精确字符/损失/往返通过不代表排版通过；见[支持边界](docx-support.md)。
- **部署**：缺试点托管、组织认证、访问范围及保留期限。仅 loopback 本地运行、独立身份和主动删除/备份，不宣称公开生产就绪。

## 续接

启动见 [README](../README.md)、[教师指南](teacher-guide.md)、[运维](operations.md)，逐项证据见 [A01–A16/T01–T14](acceptance-v2.md)。

本轮具备条件的工程实现、修复和验收已完成。下一步为外部验证：按明确授权资料和金额进行小额DeepSeek联调及账本核对，再做独立教师标签与Jev隔离对照，证据不足保持关闭；完成受管理DOCX渲染及目标教师试用后再决定扩大范围。未提供这些条件前可本地mock受控演练，不冒称真实教学验证完成。
