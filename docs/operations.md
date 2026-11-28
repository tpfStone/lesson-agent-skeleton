# 本地运行与维护

## 启动与配置

Python 3.11+；本次工程测试使用 Python 3.13.7。执行 `python -m pip install -e ".[dev]"` 后按 README 创建试用身份并启动。Web 入口是 `lesson_agent.server`，旧 `python -m lesson_agent run` 保留 v1 行为。默认仅接受本机绑定，不公开发布。没有管理员默认密码；本地 CLI 生成的高熵令牌仅以哈希保存，任务、版本、报告、原件、下载均由服务端校验所属身份。

多个教师必须用不同身份名和令牌。相同身份名的多个令牌代表同一用户。令牌存于当前标签页 sessionStorage，退出清除；服务器运行在本机，局域网/公开托管、TLS、组织认证、访问范围和保留期限需要另行落实，不能把开发默认视为已批准部署政策。

## DeepSeek 和费用

显式加载，不自动读取秘密：

```powershell
python -m lesson_agent.server check-config --env-file .env
python -m lesson_agent.server serve --env-file .env --pricing-file runtime/pricing.json
```

配置检查只输出是否已填写。`.env.example` 保留用户选择的 `deepseek-flash` 与 Jev Vercel Gateway；模型名可替换。实际模型标识以响应记录为准。不同操作有不同提示词，JSON 输出之后仍执行 schema 和业务约束验证。真实失败不会自动切换 mock。

授权需要 `ALLOW_PAID_TESTS=true`、`API_TEST_ALLOWED_PROVIDERS`、`API_TEST_DATA_SCOPE`、正数 `API_TEST_BUDGET_AMOUNT` 和币种，且任务也给出正数该币种预算。只有密钥不够。资料范围是操作者的明确授权边界：不能把未获许可的教师原稿送入仅获合成资料授权的后端。

从 `lesson_agent/config/runtime.example.json` 建立本地价格文件。`project_budgets` 为币种到金额的映射；`providers.deepseek` 放入已核实的 `PriceSchedule` 字段（币种、价格版本、每百万输入/输出、可选缓存输入和每请求价格）。模板故意没有可用价格，不能假定免费。Jev 价格在对应供应商名下。分币种分别核算，不直接加总或默认换汇。

预留采用请求 UTF-8 字节上界、封装余量及最大输出，SQLite `BEGIN IMMEDIATE` 同时约束任务/项目余额。每次尝试单独记账；适配器不暗中重试。未知用量保持预留并阻止后续该币种付费请求，取消不退还已发送请求预算。价格估计不能替代最终供应商账单。所有项目测试必须使用同一持久数据库/实验账本；不要换库规避总额。

价格文件中的项目额度不得高于 `API_TEST_BUDGET_AMOUNT` 的明确授权，币种及资料范围也必须匹配。每次预留再次取项目额度与供应商授权额的较小值；只改高项目运行配置不能放大总授权。

新模型实现 `generate(ModelRequest, CallPermit)`、`estimate` 和实际模型/用量返回；通过 providers 注入，不能持有数据库句柄。新教学配置可注入 TeachingRegistry；配置、规则、提示词与节点规范在任务创建时冻结，变化后不得用新默认冒充旧检查。

Jev 采集入口及授权命令见 [Jev 对照说明](jev-experiment.md)。默认 `python -m lesson_agent.live_experiments` 是零网络 dry run；采集与主流程使用同一项目数据库核算总预算。采集原子检查所有币种未知请求，任何币种未知均阻止下一次付费尝试。验证集必须完整覆盖，采集未完成或账本未知均不能给出正向启用建议。

## 后台、恢复与停止

本地 SQLite WAL 保存排队、租约、请求、预期检查、不可变版本和独立交付。worker 每次提交核对租约/当前条件；过期 worker 不得提交新版本或旧交付。并发默认每任务2，共享模型请求并发2。每次请求120秒、活跃任务600秒，重试最多1次，蓝图修复至多1次且与正文修订共享总2轮，默认最多24次请求；等待教师输入不计活跃时间。

服务重启会处理过期租约。已结算结果可复用，已提交候选从最近版本继续检查，不重复消费已完成修订。未知外部请求中断会显示 `interrupted_unknown_request`，保留账本而不盲目重发。终态写入与快照之间中断，可从保存版本及绑定报告重建交付，导出重试不调用模型。

恢复能力属于持久结果/检查点恢复，不承诺外部 API 恰好执行一次。取消后的已发调用仍可结算。针对失败、超时、用量不明应先核实供应商 request/账单；本版不提供自动解除未知预留的网页操作。

## 保存、删除、备份和恢复

默认用户主动删除前保留。原件以 BLOB 与解析记录分开保存，导出亦在数据库中；API删除任务会清理内容、报告、事件、导出及不再被引用原件，但保留去内容的费用账本，避免通过删除退预算。未被任务引用的上传可以单独删除。衍生任务需先删除，以保留父子关系。

```powershell
python -m lesson_agent.server --db runtime/lesson-agent.sqlite3 backup runtime/backups/lesson-20260924.sqlite3
python -m lesson_agent.server --db runtime/restored.sqlite3 restore runtime/backups/lesson-20260924.sqlite3
python -m lesson_agent.server --db runtime/restored.sqlite3 serve
```

备份使用 SQLite backup API，包括原件、报告、费用与身份令牌哈希。恢复只写新的目标文件并校验完整性；不能覆盖正在使用数据库。恢复前停旧服务，确认选择的数据时间点。备份中的删除不会自动传播：操作者需要独立删除或按试点保留期限销毁备份；恢复也会复活备份时仍存在的身份，必要时轮换令牌。当前没有云备份、公开知识库、跨用户样例收集或自动定时任务。

## v1/v2 数据迁移

旧表和 CLI 不被覆盖。v2 新建 `p_` 前缀表与 `product_schema=2`；旧内容和报告仍通过旧CLI按原语义读取。v2不会给旧记录自动补成新语义检查。若要把旧稿带入教师页面，可从旧JSON按人工确认条件迁入或导出DOCX再显式导入；不把旧mock报告当作v2通过结果。

新版版本不可 UPDATE，候选通过唯一提交器写入，报告带稿件/条件/规则/提示词指纹。可在用户主动删除时物理删除内容；审计费用记录不删除。新增schema采用添加字段/表，外部教师试点前应保留备份并验证恢复。

## 可选浏览器工程验证

`python scripts/browser_smoke.py --launch-server` 面向当前 Windows 上安装的 Chrome，额外需要可选 `websockets` 包（不属于 Web 运行依赖）。脚本使用独立 headless 浏览器、合成身份与本地 mock 服务，证据写入 `runtime/browser/`，结束关闭自己启动的进程。它不执行真实供应商或教师专业验证。其他环境复跑前应调整浏览器可执行文件路径，并确保 8001 和 9223 未被占用。
