# 工程评测工具独立审查

日期：2026-09-24。审查人：`model_adapters` subagent；被审实现作者为 `baseline_audit`，本审查没有修改其生产代码、测试或案例说明。

对象为未提交工作区：`lesson_agent/product_evaluation.py`、`tests/test_product_evaluation.py`、`docs/engineering-cases.md`。结论：EV01 经作者修复、非作者复查后关闭，目前没有未关闭的确定缺陷。最终复查 SHA-256：

- `product_evaluation.py`：`A729456099A952C953D73D48319E260FADDE5F93AF2D5074514731D812B34F99`
- `test_product_evaluation.py`：`230DF4A067D1EE0D9095B4AF944DE3B97E56DA1B23BD695BBEC571AEE8EA8059`
- `engineering-cases.md`：`8CD50484B3FA1DA15AC55DD13E00C6C8B06C818A029BDDA2BFF1702054A7C81C`

## 实际执行

```powershell
python -m lesson_agent.product_evaluation --output runtime/review-evaluation
python -m pytest tests/test_product_evaluation.py -q
```

初审 CLI 返回 0：24/24 场景和配对实验通过，共 27 个任务、66 次模拟请求、已验证费用 0，测试 4 passed in 8.90s。另从报告引用的唯一 run artifact 枚举实际调用账本，独立求和同样为 66，没有把案例汇总与配对汇总重复相加。修复后独立复跑：**5 passed in 10.52s**；CLI 再次返回 0，**24/24、27 个任务、66 次模拟请求、0 外部请求，acceptance_passed=true**。报告为 `runtime/review-evaluation/report.json`，并保留逐案例断言、运行输入/配置/版本/调用记录。

配对实验最终复查三个持久化时点（毫秒）：standard 为 163.345 / 264.593 / 343.560；single 为 111.607 / 212.452 / 294.927。它们仅为该轮本地模拟持久化边界，不能用于真实模型速度推断。

## 确定发现

### EV01（已关闭）：相同冻结输入的工程变体跨原件组

严重性：P2（数据集分组元数据不准确；当前工程行为验收结论不因此变成失败，但后续独立验证拆分会泄漏）。位置：`product_evaluation.py:_CASE_ROWS` 中 E04、E20、E21、E22、E24；`tests/test_product_evaluation.py:test_same_original_document_variants_share_group_to_avoid_data_leakage`；`docs/engineering-cases.md` 关于后续组边界的说明。

独立从运行产物计算 `digest(snapshot['task'])`，以下六例的完整 TaskSpec 哈希完全相同：

```text
09da06216976d98a7669629aa41b5392b496a13a1ab9cb10943e74a9faa2f6dd
E01 water-baseline
E04 shadow-profile
E20 budget-exhaustion
E21 cancel-queued
E22 cancel-inflight
E24 delivery-crash
```

这些场景只改变后端/配置/故障或调度条件，合成教学输入来自同一 `synthetic_conditions()`。现有分组测试只检查 E07–E17 和 E23，未覆盖同输入的新建工程变体，因此会错误地把上述变体当作不同原件组。

建议：合并同输入及明确派生来源的组，或明确区分“工程故障类别”和“用于数据集拆分的原件组”。补充基于实际冻结输入哈希的跨组重复检查。当前没有训练/验证准确率宣称，无需撤回 24 个工程断言通过；应修正用于未来拆分的元数据。

修复与非作者复查：作者将这六例均归入 `water-baseline`；`Evaluation.create()` 在创建任务之前按完整冻结 TaskSpec 哈希登记原件组，跨组重复立即使断言失败；报告新增 `input_group_registry`。独立读取最终产物，该哈希恰对应 `E01/E04/E20/E21/E22/E24` 和唯一 `water-baseline` 组。新增故意把 E04 改到另组的测试已实际通过，确认失败发生在创建任务和发送请求之前。已有派生 E07–E17/E23 保持同组。EV01 关闭。

## 已核对且未发现阻断的部分

- 配对两边使用同一 TaskSpec，配置只切换 `single_call_experiment`；模型后端、教学配置、规则、并发、调用/修订上限和收费预算均相同。每边仍执行两个评审调用和相同 14 条规则。
- 三个时点由 Store 成功持久化后使用单调时钟记录，区分初稿、必要评审落库和三个文件成功保存；未用模型自报延迟替代，也未把评审保存当作教学达标。
- `Evaluation.check()` 对失败断言抛出异常，`run_case()` 保存错误并标失败；空断言场景也不能通过。专门测试已经复现执行前异常会保存为失败。越权补丁、错误哈希、无效蓝图、预算不足、取消和恢复各有行为断言。
- 模拟提供方由工具明确构造，不加载 `.env` 或真实后端。故障注入位于评测 Mock 与 Store 子类，未改生产代码。用量账本逐请求校验 actual/reserved 均为 0、币种为空；不是直接把真实 unknown 写成零。
- 报告同时保存 synthetic、draft、simulated 和尚未教师审核的边界；没有用 Mock/DeepSeek 输出充当教师真值。默认实验不开启，真实速度与质量结论均为 insufficient。
- 默认独立数据库与新评测身份可重复执行，报告引用本轮任务，旧数据库版本不覆盖；同目录报告更新行为已在文档说明。工具明确不承诺从半份报告续跑。
- 代码哈希在运行前后比较，不一致会让总验收失败；本轮没有代码变更导致的不一致。

这份审查证明的是工程工具行为与记录口径。没有执行真实供应商调用、课堂测试、教师标注或浏览器交互；专业适用性和实际效率缺口继续保留。
