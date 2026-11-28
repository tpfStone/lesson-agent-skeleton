# 环境配置：DeepSeek 与 Jev（Vercel AI Gateway）

> 2026-09-24 开发更新：v2 适配器、显式 `.env` 加载和预算门禁现已实现，旧CLI仍是离线骨架。使用 `python -m lesson_agent.server check-config --env-file .env` 仅检查存在性；真实服务用 `serve --env-file .env --pricing-file runtime/pricing.json`。额外需要 `API_TEST_ALLOWED_PROVIDERS`、`API_TEST_DATA_SCOPE`、版本价格、任务/项目正数预算。下文“准备/尚未接入”的段落是本次开发开始前的历史配置说明，不代表当前 v2 状态。实际能力与未完成验证见 [维护说明](operations.md) 和 [实施台账](implementation-status.md)。本轮没有真实供应商调用。

更新：2026-09-24。当前约定：DeepSeek 官方直连，Jev 通过 Vercel AI Gateway。

## 现在在哪里填写

在项目根目录的 `.env` 文件填写真实配置。本机路径为 `D:\projects\新建文件夹\.env`，与 `README.md`、`pyproject.toml` 同级。本次已为本机创建空值配置文件；克隆仓库后可在项目根目录执行以下命令创建，已有文件时不会覆盖：

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
notepad .env
```

保存为 UTF-8，保持文件名为 `.env`，不要保存成 `.env.txt`。每行一个 `名称=值`，不需要 `$env:` 前缀。真实密钥只填 `.env`；`.env.example` 是可提交的空值模板，不填写真实密钥。Git 已忽略 `.env` 和 `.env.*`，仅保留 `.env.example`。

**当前只是为后续开发准备配置：现有 CLI 不会读取 `.env`，真实 DeepSeek/Jev 适配器也尚未实现。填完不代表已经接通或验证密钥。** 默认运行仍使用 mock；`--provider real` 仍会报告真实模型未接入。本次没有发起模型请求。

## DeepSeek 填写项

- `DEEPSEEK_API_KEY`：填写 DeepSeek 平台创建的 API 密钥。
- `DEEPSEEK_BASE_URL`：保留 `https://api.deepseek.com`。
- `DEEPSEEK_MODEL`：已按用户选择，在本地配置和模板中设为 `deepseek-flash`。

截至 2026-09-24，官方文档确认 API 模型 ID `deepseek-flash` 对应 **DeepSeek-V4.1-Flash**。配置使用 `deepseek-flash`，版本对应关系以调用时官方文档为准。[DeepSeek 官方入门文档](https://api-docs.deepseek.com/zh-cn/)、[官方更新日志](https://api-docs.deepseek.com/zh-cn/updates/)

## Jev 通过 Vercel AI Gateway 填写项

在 Vercel 控制台选择相应团队，进入 **AI Gateway → API Keys → Create key**，将生成的 Gateway 密钥填入本地 `AI_GATEWAY_API_KEY`。本地开发可以直接使用 Gateway API key。[Vercel 鉴权说明](https://vercel.com/docs/ai-gateway/authentication-and-byok)

以下非秘密配置已预填：

```dotenv
AI_GATEWAY_API_KEY=
JEV_PROVIDER=vercel-ai-gateway
JEV_ENDPOINT=https://ai-gateway.vercel.sh/v1/evaluate
JEV_MODEL=typesafe-ai/jev
JEV_MODE=off
```

这里的 `JEV_ENDPOINT` 是完整 HTTP 请求地址。Vercel 的新接入示例使用 `POST /v1/evaluate`，请求带 `model`、`state`、`questions`，并使用 Gateway 密钥进行 Bearer 鉴权。Jev 走 evaluation 接口，不能直接套用普通 `/chat/completions` 调用。[Vercel Jev HTTP 接口说明](https://vercel.com/changelog/ai-gateway-now-supports-typesafe-clients-and-http-api-for-jev)

`JEV_PROVIDER` 是本项目为后续适配预留的配置名。原开发总规格中的 `JEV_API_KEY` 和 `https://api.typesafe.ai/v1/systemone` 是 TypeSafe 直连方案；本次选择 Gateway，按本页填写 `AI_GATEWAY_API_KEY` 和 Gateway 地址即可，无需另外填写 TypeSafe 密钥。

当前可以在本机运行 Python 后端并通过 HTTPS 调用 Gateway，无需为了使用 Gateway 先把本项目部署到 Vercel。后续若部署后端到 Vercel，再到该项目的 **Settings → Environment Variables** 设置服务端变量、选择适用环境，并重新部署以使变更生效。[Vercel 环境变量说明](https://vercel.com/docs/environment-variables)

## 先保留的开关与预算

```dotenv
JEV_MODE=off
ALLOW_PAID_TESTS=false
API_TEST_BUDGET_AMOUNT=0
API_TEST_BUDGET_CURRENCY=
```

这些是后续实现的配置契约，目前还没有程序读取或执行它们。现在先保留上述值，填写密钥不表示开启调用或同意实验费用。

后续接入时：`off` 不调用 Jev；`shadow` 仅做对照、不控制业务分流；`enabled` 仅作用于获准决策。真实实验需要明确金额、币种及两家服务的费用口径；多个币种不能直接相加，也不能把临时免费活动当作长期零费用。

## 后续接入需要完成

1. 实现显式配置加载，读取指定 `.env`，约定服务端进程环境变量优先；不能仅创建文件就声称已加载。
2. 实现配置存在性检查，仅报告“已填写/缺失”，不输出密钥、密钥片段或包含密钥的异常。
3. 实现 DeepSeek 生成/评审适配器和 Jev Gateway evaluation 适配器，以及超时、异常回退、预算控制与费用记录。
4. 在约定的测试范围与预算内联调，分别确认配置加载、鉴权、模型可用性和响应契约；离线测试继续默认使用 mock。

不要将密钥放入聊天、提示词、教案导出、日志或 `NEXT_PUBLIC_` 等浏览器可见变量。后续检查配置时也不应直接打印整个 `.env`。
