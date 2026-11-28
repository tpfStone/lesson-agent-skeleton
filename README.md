# 教案工作室：本地教师受控试用

当前新增 v2 Web 系统，保留下方 v1 CLI 和历史 SQLite 数据。支持普通新建、局部优化、复杂多课时三路径；指定历史版本、DOCX、四维评审接口、有界修订、后台执行及访问隔离。**默认是离线模拟，工程测试不代表教学质量已验证。真实 DeepSeek/Jev 与教师评阅尚未执行。**

2026-09-25 工程验收：220项测试、24/24工程场景、13项实际浏览器检查通过，安装包已隔离安装验证；非作者审查发现已修复并复验。真实模型、教师反馈、Word逐页版式和部署条件仍待补齐，详见台账。

```powershell
python -m pip install -e ".[dev]"
python -m lesson_agent.server --db runtime/lesson-agent.sqlite3 user teacher-local
python -m lesson_agent.server --db runtime/lesson-agent.sqlite3 serve
```

第二条命令生成本地访问令牌。打开 `http://127.0.0.1:8000`，在登录页输入令牌；默认仅绑定本机。创建第二个身份用于隔离试用时，将 `teacher-local` 换成不同名字。令牌不是供应商 API 密钥，不要把 DeepSeek 密钥填入网页。

- [实施台账与外部缺口](docs/implementation-status.md)
- [教师使用指南](docs/teacher-guide.md)、[维护、预算与恢复](docs/operations.md)
- [验收证据](docs/acceptance-v2.md)、[模型接口](docs/provider-contracts.md)、[DOCX 支持边界](docs/docx-support.md)
- [Jev 对照](docs/jev-experiment.md)、[独立模型审查](docs/review-models.md)、[独立核心审查](docs/review-core.md)、[独立 DOCX/UI 审查](docs/review-io-ui.md)
- [工程场景](docs/engineering-cases.md)、[独立评测审查](docs/review-evaluation.md)、[独立采集审查](docs/review-live-experiments.md)

```powershell
python -m pytest -q --junitxml=runtime/test-results-v2.xml
python -m lesson_agent.product_evaluation --output runtime/acceptance-v2
python -m lesson_agent.decision_experiments --output runtime/acceptance-v2/jev-replay.json
python -m lesson_agent.live_experiments --output runtime/acceptance-v2/live-dry-run.json
python -m examples.extensions_v2
```

真实模式必须显式加载 `.env`、配置版本价格、供应商/资料授权以及任务与项目预算。密钥存在不会自动启用收费。Jev 主流程保持 off；实验用独立采集与回放工具。未获预算时上述离线命令不会发送供应商请求。

---

## 以下为保留的 v1 骨架说明（历史接口，非当前 Web 能力清单）

依据三份附件，范围以《教案Agent节点规格与开发顺序》第 13 节为准。**当前是离线模拟工程验证，教学规则为待教师验证初稿。** 无需模型密钥、联网服务或数据库服务器。

根目录的三份原始方案已随源码提交，作为项目设计依据： [产品需求基线](教案系统重构开发基线.md)、[Agent 框架与 Jev 提速方案](教案Agent框架设计与Jev提速方案.md)、[节点规格与开发顺序](教案Agent节点规格与开发顺序.md)。运行与测试不依赖这些文档；密钥、数据库和运行产物仍保留在本地。

## 提前准备 API 配置

DeepSeek 与 Jev（通过 **Vercel AI Gateway**）的填写方法见 [环境配置文档](docs/environment.md)。真实密钥填写项目根目录 `.env`；可提交的空值模板为 [.env.example](.env.example)，本地 `.env` 已加入 Git 忽略规则。

当前仅准备配置文件，CLI **尚未加载 `.env` 或接入真实 API**；填写密钥不会启用联网调用。后续接入需要实现显式加载、模型适配和预算控制。

## 启动

在本目录使用 Python 3.11+。已在 Python 3.13.7 / Windows 环境运行验证。

```powershell
python -m pip install -e ".[dev]"
python -m lesson_agent run --input examples/minimal.json
```

如果环境已有 Pydantic 2.12.5，可直接运行第二条命令。本次使用现有依赖，没有修改其他项目。

PowerShell 终端中文乱码时，在当前会话设置输出编码：

```powershell
$env:PYTHONIOENCODING = "utf-8"
```

命令返回任务 ID、两个版本 ID、运行/检查状态、调用数，以及实际生成的 JSON/Markdown 文件路径。默认输入为科学、五年级、“用材料证据解释蒸发现象”；默认 45 分钟标为试验配置默认值。样例故意让初稿 A3 缺少反馈行动，检查后只补丁修订 A3，再次检查并导出。

预期正常结果是 `run_status=completed`、`check_status=incomplete`、`model_mode=simulated`。R2/R4 的模拟执行完成；尚未实现的必查 R1/R3 明确缺失。因此“流程结束”不表示“全部检查通过”。学情不足时，R4 的适切性结论为 `undetermined`。

## 复现验收

```powershell
python -m pytest -q --junitxml=runtime/test-results.xml
python -m lesson_agent --db runtime/acceptance.sqlite3 --output runtime/acceptance evaluate
python -m lesson_agent --output runtime/acceptance contracts
```

`evaluate` 实际运行 8 个用例：mock-a、mock-b、第二个教学配置、串行、有限并发、新增 R5、更新量规与提示词、R5 超时。报告生成在 `runtime/acceptance/evaluation-report.json`，各运行的完整配置、节点尝试、预期工作集合和版本保存在 SQLite。自动测试进一步验证取消、预算、超时、返工上限、旧结果、重复结果、证据定位、覆盖、权限与导出失败。`runtime/` 为本地产物目录，不随仓库提交；克隆后执行上述命令即可生成。

这些测试证明的是工程行为，不证明真实模型提速、教案质量或课堂效果。

本次实测（2026-09-23）：**45 项 pytest 测试通过，0 失败，耗时 116.59 秒；8/8 扩展评测通过**，并成功构建 wheel 安装包。上述测试命令会生成 `runtime/test-results.xml`。如需构建安装包，可运行 `python -m pip wheel --no-deps --wheel-dir runtime/dist .`。

正常闭环会生成同一快照的 Markdown 教案样例与 JSON，文件路径在命令输出中列出。该运行保存初稿和修订稿，发生 9 次模拟调用，已知模拟费用为 0；最终仅 A3 的 feedback_action 字段改变。

## 常用命令

```powershell
python -m lesson_agent run --provider mock-b --profile science-trial
python -m lesson_agent run --concurrency 1 --idempotency-key trial-001
python -m lesson_agent create --input examples/minimal.json
python -m lesson_agent execute <run_id>
python -m lesson_agent inspect <run_id>
python -m lesson_agent version <version_id>
python -m lesson_agent cancel <run_id>
python -m lesson_agent export <run_id>
```

`--db`、`--output` 是全局参数，放在子命令前面。`create` 仅持久化入队；`execute` 在当前 CLI 进程执行。另一个终端可对同一数据库调用 `cancel`，运行器在节点及调用边界观察取消。历史读取不依赖仍在运行的进程；进程崩溃自动恢复尚未实现。

同一幂等键与相同请求/配置返回同一任务；内容或配置不同则拒绝。`export` 只从已冻结快照重新导出，不重新调用模型。Python 接口还可通过 `service.exporter.export(run_id, ("md",))` 单独重试一种格式。

## 已实现

- 新建教学条件、多维准备、依次形成目标/学习证据/活动蓝图、蓝图早期检查、单生成器、N41 统一提交、程序校验、R2/R4 有限并发、覆盖汇合、局部受限修订、保存读取与真实 JSON/Markdown 导出。
- 20 个节点的具体输入输出 schema、NodeSpec、带身份/指纹/版本/用量/出处的 NodeResult。N50 负责计划，必查集合先登记再派发。
- 教学配置、量规、提示词、模型、节点、执行策略、汇合、修订、评测接口及实际替换/扩展示例。详见 [lesson_agent/extensions.py](lesson_agent/extensions.py) 与测试。
- 不可变教案版本、父子关系、真实字段差异；幂等创建；任务/检查/教师/导出状态分离。
- 同一总预算下的并发预留、有限重试/返工、取消、总时限、未知费用保留。过期结果不计入覆盖，已结束尝试不能被迟到结果覆盖。
- JSON/Markdown 从同一交付快照生成，写入并回读验证成功后才记录成功；一种导出失败不影响另一种。

## 模拟部分

- `mock-a/1`、`mock-b/1` 为确定性模板与样例行为，生成内容不同，调用路径一致。初稿故意缺少反馈行动，用于验证修订闭环。
- R2/R4 基于样例行为标签和明确字段进行模拟判断，不能评价任意真实教案文本。可计算的 ID、时长、来源、权限与版本检查为实际程序逻辑。
- DecisionProvider 默认 `disabled`，Jev 无真实调用；`mock-unknown`、`mock-timeout` 演示回退。决策建议不能授予权限或减少必查。
- 调用数为真实发生的模拟调用数，费用为模拟的 0；超时响应未知时账本标记 unknown，不把未知记成已知零。
- 五条教学/业务量规均标记 `draft_pending_teacher_validation`，包含阶段职责、正例、反例和信息不足样例。

## 未实现与后续

- 真实模型/Jev 网络适配、供应商费用结算与校准；`--provider real` 明确报未配置，不自动冒用模拟结果。
- R1 内容与依据、R3 教师要求与保留的完整语义评审；学科专业量规和教师验证。
- DOCX 导入、原稿优化、基于指定历史稿继续优化、DOCX 导出。底层局部补丁和保护边界已有单元验证，尚不代表这些产品场景已经完成。
- 正文评审发现目标/证据设计问题时，修订计划定位到 N31 并进入待输入状态；自动重新设计及暂停后继续执行留待下一阶段。初次生成前的蓝图有限返工已实现。
- Web 页面、HTTP 任务服务、身份认证/租户隔离、生产队列与分布式恢复、删除保留/备份恢复政策及教师试用。当前 CLI 仅用于本地工程验证。
- 缓存、多个生成 agent、复杂并发生成、课堂模拟与效率实验。

**未宣称 A01–A16 全部通过。** 下一阶段先接入真实模型与教师标注样例，补齐 R1/R3，再推进受限 DOCX 与指定版本优化。

## 代码导航与扩展

- [contracts.py](lesson_agent/contracts.py)：领域数据、节点、调用与评测契约。
- [registry.py](lesson_agent/registry.py)、[config](lesson_agent/config)：配置/量规/提示词/节点注册表；已有 ID/版本不可覆盖。
- [providers.py](lesson_agent/providers.py)：生成/评审与决策协议，两个模拟后端及未配置后端。
- [nodes.py](lesson_agent/nodes.py)：节点执行职责、N41 唯一正文入口。
- [runtime.py](lesson_agent/runtime.py)：NodeRunner 将具体类型的执行输出包装为校验后的 NodeResult，管理期限、尝试与有限并发。
- [policy.py](lesson_agent/policy.py)：规则、工作集合、版本/证据/覆盖汇合、修订计划。
- [storage.py](lesson_agent/storage.py)、[exporting.py](lesson_agent/exporting.py)：持久化、账本与快照导出。
- [service.py](lesson_agent/service.py)：最小闭环编排。
- [evaluation.py](lesson_agent/evaluation.py)、[tests](tests)：实际评测与回归。
- [design.md](docs/design.md)：工程决策和集中管理的产品待定项。

添加检查维度的实际例子是 `extension_catalog()` 与 `register_extra()`：注册新量规、绑定新配置、注册具体类型的执行者，再注入 `LessonService`，主流程自动形成 R5 工作单。更新量规必须注册新版本并绑定新的教学配置；更改必查标准同时更新 policy_version。当前无结果缓存，任何新运行都重新检查，旧报告保持原配置。

本地试验限额集中在 `Limits`：并发 2，每工作单重试 1 次，正文/蓝图返工各 1 次，模型调用最多 40 次，节点超时 2 秒、任务超时 30 秒。生产限额、首发学科、默认课时、保存与安全策略仍待产品确认。
