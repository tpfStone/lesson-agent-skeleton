# 模型适配契约与离线证据

核对日期：2026-09-24。实现位于 `lesson_agent/model_backends.py`。本次没有读取 `.env`、没有发送收费请求；HTTP 测试使用 `httpx.MockTransport`，不能证明真实密钥、账户或模型联通。

## 生成接口

`GenerationProvider` 定义 `name`、`mode`、`model_id`、`estimate(ModelRequest) -> (reserved_amount, currency, price_version)` 以及 `await generate(ModelRequest, CallPermit | None) -> ModelResponse`。主编排可替换后端而不改变内容提交器。操作专属提示词由主流程提供；适配器保持 operation、profile 和 prompt 版本、schema 及返工错误。

`DeepSeekProvider(settings, pricing=PriceSchedule(...), transport=None)` 使用一次 HTTP POST。不使用 SDK 自动重试，不重定向、不继承系统代理，也不在真实失败后退回 mock。调用身份、用量和响应模型取自实际响应；没有返回用量时保持 null。`ProviderFailure` 只含安全代码、`retryable` 和可知的 `usage`，不含服务商错误正文或密钥。

错误区分认证、无效输入、限流、供应商故障、超时、响应丢失、拒绝、截断、空输出、JSON/Schema 错误。重试由中央编排按预算和次数决定。重试必须签发新的 attempt/request ID，单个适配器实例拒绝已尝试 request ID；跨进程幂等、累计预算及 unknown 请求恢复由持久账本负责。

DeepSeek 保留用户已经配置的 `deepseek-flash` 和官方 URL。JSON 模式设置 `response_format={"type":"json_object"}`，提示明确要求 JSON；`max_tokens` 有界，关闭 thinking 以保持本轮输出预算可界定。JSON 模式不等于业务结构正确，适配器验证 Pydantic 生成的受限 JSON Schema 子集，内容提交器仍须再次调用对应 Pydantic 模型及业务校验。验证支持本地 `$defs/$ref`、对象、数组/元组、联合、数值和长度约束；拒绝远端 schema 引用或未知关键字，不隐式联网取 schema。[DeepSeek JSON 文档](https://api-docs.deepseek.com/guides/json_mode/)、[Chat 参数文档](https://api-docs.deepseek.com/api/create-chat-completion/)

## 显式配置和授权

只有 `load_env(path, environ=None)` 会读取指定配置文件；模块导入与 `ProviderSettings.from_env()` 不寻找或自动加载文件。进程环境优先，解析不执行变量、命令或插值。`presence()` 只输出密钥是否存在；设置对象的 repr 不包含密钥。

已有变量继续有效：`DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL`、`AI_GATEWAY_API_KEY`、`JEV_API_KEY`、`JEV_PROVIDER`、`JEV_ENDPOINT`、`JEV_MODEL`、`JEV_MODE`、`ALLOW_PAID_TESTS`、`API_TEST_BUDGET_AMOUNT`、`API_TEST_BUDGET_CURRENCY`。

新增授权范围变量：

- `API_TEST_ALLOWED_PROVIDERS`：逗号分隔，准确匹配 `deepseek`、`vercel-ai-gateway` 或 `typesafe`。
- `API_TEST_DATA_SCOPE`：明确资料范围标识，由中央调度核实实际请求属于该范围。
- `JEV_ENABLED_DECISIONS`：enabled 状态的获准决策 ID；当前业务适配仅支持 D1 2.0 的冻结选项。问题版本或选项变更回到待验证状态。

真实请求必须同时具有收费开关、供应商白名单、非空资料范围、正金额/币种、凭据、价格，以及中央账本的匹配 `CallPermit`。permit 的 request ID、供应商、资料范围、币种必须一致，预留至少覆盖当前估算且不超过配置总额。零预算禁止调用。影子调用适用同样规则，MockTransport 测试也通过相同授权检查。

## 价格与中央账本

`PriceSchedule(currency, version, input_per_million, output_per_million, cached_input_per_million=None, request_fee=0, input_overhead_tokens=1024, jev_output_token_bound=4096)` 由明确核实过的价格配置注入，代码没有供应商价格默认值，不把促销当长期免费。

输入预留按完整 HTTP JSON 请求 UTF-8 字节数加封装 token 上界计算；输出按已设上限，金额向外舍入。币种不自动转换。DeepSeek 命中缓存但未配置缓存价格时费用为 unknown；已知 token 用量结合版本价格计算的费用仍需与供应商账单核对。Jev evaluation 无生成式 max_tokens 字段，其输出 token 预留上界是显式估算配置，需要真实联调核实；本地预留并非供应商最终账单保证。

主 agent 的中央账本须在请求前原子预留，在成功、失败、取消和超时后结算。未知用量保留预留，不能当零费用释放；并发、重试、影子对照与任务恢复共享累计限额。适配器不会独自宣称已完成两级预算账本。

## 决策接口

`RuleDecisionProvider` 只读明确字段（结构重构、课时数、定位范围和显式修改类别）；不把简单词匹配冒充语义判断。`GenericDecisionProvider(generation_provider)` 使用可替换生成后端提出结构化 choice。规则、通用模型和 Jev 使用相同 `DecisionRequestV2` 及 `DecisionResultV2`；未知判定输出 abstain/insufficient_information。

`JevDecisionProvider` 当前用 choice 实现 D1：检查问题 ID、类型、完整选项集合、有限概率、概率和、最高概率选项及可选 confidence。它保留原始分布，不把概率等同于教学准确率。可配置的概率阈值只标作实验参数。off 不发请求；shadow 返回规则业务决定，单独在 `observations[input_fingerprint]` 保存 Jev 观测；enabled 只允许白名单内已冻结的问题。任何模式不能扩大修改或收费权限。

Jev permit 的 request ID 为 `decision_request_id(request, attempt=1)`，最多一次追加尝试使用 `attempt=2`。两个 ID 均绑定同一冻结请求哈希；`decide(..., request_id=...)` 和 `GenericDecisionProvider.model_request(..., request_id=...)` 可显式传入，省略时使用 permit ID。拒绝任意不匹配 ID 及第三次尝试。两次请求均先独立预留，中央调度只重试允许重试的错误。失败和超时保存实测耗时。shadow 返回结果携带此次影子用量，实际 Jev 模型与执行状态见 observation；审计和实验应保存 observation，业务不得据此改变分流。

Gateway 使用 `POST https://ai-gateway.vercel.sh/v1/evaluate`、`typesafe-ai/jev`、Gateway Bearer key；直连使用 `POST https://api.typesafe.ai/v1/systemone`、`jev-latest`、TypeSafe key。二者 choice 都返回 `choice` 和 `probabilities`；Gateway 用量为 `inputTokens/outputTokens`，confidence 可在 provider metadata；直连使用 `input_tokens/output_tokens`。Gateway 请求限定 TypeSafe 并要求 zero data retention。[Gateway HTTP 文档](https://vercel.com/docs/ai-gateway/modalities/evaluation)、[TypeSafe HTTP 文档](https://docs.typesafe.ai/api)

## 未完成的外部验证

需要用户明确的供应商、资料范围、总额/币种、可用凭据和版本价格后，才能运行真实联调并核对实际响应格式、错误类型、计费与输出上界。密钥存在不代表已授权。教师专业标签、阈值校准和端到端效率证据仍缺；Jev 默认保持 off。
