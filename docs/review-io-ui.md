# DOCX / 教师界面独立审查

审查人：`model_adapters` subagent，非 `document_io.py` 与 `static/*` 作者。日期：2026-09-24。生产代码只读；仅创建本审查记录。审查对象是尚未提交的工作区快照，不能当作已发布版本审计。

复查结论：**IO01、IO02 均已关闭**。作者修复后由本非作者 agent 独立复验，`document_io.py` 新 SHA-256 为 `2012A07E57960E0EC7A851530312CDB5BD1404B5B89E95F401ADB0EB67AC8D9E`。下文保留初始快照与复现，便于核对修复来由。

复查实测：`tests/test_document_io.py` **44 passed in 0.10s**；另独立构造 `A\rB\r\nC\t D` 的正文及表格，DOCX 往返均逐字符相同。分别构造 sdt、customXml 包裹行，解析后 `tables=0`、`complex_tables loss=True`、`mapped_table=False`，不再发布不完整整表映射。没有发现这两项修复导致的新阻断。

快照 SHA-256：

- `lesson_agent/document_io.py`：`33F211F680F855C39E02E594C976BCA9989C7D42E5631C394EF1ED821C901048`
- `lesson_agent/static/app.js`：`61AD902D0DECEBD1D2A9DC8C99E4E7E2C14DE1E70C332053878B169552F194D6`
- `lesson_agent/static/index.html`：`FB80929342930C547ED6DADE58D017B3900D5DBA6035E8CC1228E2F4FEEF8923`
- `lesson_agent/static/style.css`：`8DC3A6DEC78E4B0EB0EF74CEC8A93299E074F00EE2CB9EF03F2F49330210FCEA`

另只读核对 `web.py`、`product_service.py` 和 `product_store.py` 的导入/导出/原件归属接口，以确认前端权限表达与服务端行为一致。

## 确定缺陷

### IO01：DOCX 导出静默改变原样保护文本中的 CR

严重性：P1（违反原样保留与同一冻结内容的格式交付契约）。位置：`document_io.py:_paragraph` 第 465 行、`_xml_bytes` 第 483 行。

触发：冻结正文或表格单元格包含 U+000D，例如从 `<w:t>A&#13;B</w:t>` 读入的 `A\rB`。`_paragraph` 保留 CR 到 ElementTree 文本，而 `_xml_bytes` 输出原始 CR；再次按 XML 解析时被规范化为 LF。

独立复现：使用 `tests/test_document_io.py` 的 `delivery_fixture()`，替换内容为 `Block(block_id="cr-block", text="A\rB")`，更新 `content_hash` 后 `render_docx(delivery)`，再用 `DocxAdapter.parse()` 读取。结果：

```text
exact_CR_preserved = False
normalized_LF_present = True
losses = ()
```

影响：JSON 与冻结正文仍保存 CR，DOCX 文字变为 LF，且解析器不报告此变化。不能以文件可打开或内容非空当作原样保留通过。

建议：在 XML 序列化时将文本 CR 安全写成字符引用 `&#13;`；覆盖普通段落、表格、CR、CRLF 与混合空白回归。保持不静默归一化。

### IO02：含未解析整行的表格仍通过整表原样保护预检

严重性：P1（关键保护内容的完整性不足仍进入模型修改）。位置：`document_io.py` 第 314–344、351 行；关联 `product_service.py` 对 exact 保护的叶路径检查。

触发：表格含一个直接 `w:tr` 和一个表格级 `w:sdt` 行内容控件。后者的 `w:sdtContent/w:tr` 内还有原文。当前解析只取直接行，控件行被记录为 unknown_content；但直接单元格映射和整个表格 `/blocks/0` 映射仍发布。完整性校验仅枚举剩余规范化行，因此漏掉未解析的受保护内容。

独立输入结构：

```xml
<w:tbl>
  <w:tr><w:tc><w:p><w:r><w:t>kept</w:t></w:r></w:p></w:tc></w:tr>
  <w:sdt><w:sdtContent>
    <w:tr><w:tc><w:p><w:r><w:t>omitted</w:t></w:r></w:p></w:tc></w:tr>
  </w:sdtContent></w:sdt>
</w:tbl>
<w:p><w:r><w:t>editable</w:t></w:r></w:p>
```

用同一测试工厂封成 DOCX，通过临时 SQLite 的 `ProductService.upload()` 上传，创建 `upload_optimize` 任务：`Protection(kind="exact", path="/blocks/0")`，仅允许改 `/blocks/1/text`。离线执行实际结果：

```text
parsed table_rows = (('kept',),)
loss_count = 1
whole_table_is_mapped = True
existing_whole_table_protection_guard_accepts = True
status = completed
reason = draft_requires_review
model_calls = 3
first_table_rows = [['kept']]
```

影响：原文件未覆盖，损失也有展示，但明确整表原样保护仍未阻止进入修改；交付规范化表已经缺原稿中的控件行，不应被视为可可靠保护的整表。

建议：表格级未支持内容令该表不再视为完整简单表，或保存单独的容器完整性信息，并让整表/全正文保护核对包含被省略的元素。不能只核对解析后恰好剩下的叶字段；可见且独立完整的单元格保护可另行支持。

## 已执行验证与未发现阻断的范围

- `python -m pytest tests/test_document_io.py -q`：41 passed，0.08s。覆盖 ZIP 边界、路径、压缩比例、DTD/ENTITY、错误 XML、原件映射、部分文本不伪造 exact 映射、导出信息和不支持内容说明。
- `node --check lesson_agent/static/app.js`：通过。
- `python -m pytest tests/test_product_api.py -q`：4 passed，1.46s，包括两个身份的资源隔离、原件下载归属及删除。
- 前端所有资料/正文/检查/错误呈现使用 `textContent` 或 `createTextNode`；没有 innerHTML、HTML 字符串拼接注入、eval 或不可信外链。
- 令牌使用 Authorization 请求头、sessionStorage；退出清除状态与令牌，响应检查防止旧身份请求在切换后写入新状态。没有把供应商密钥放入浏览器接口。
- 历史优化使用明确 `state.base.version_id`；切换候选后报告按 version ID + content hash 过滤。下载区明确仍对应冻结交付，且只有 succeeded 格式显示下载。
- 导出从持久冻结 delivery 读取，各格式独立保存成功/失败；重试导出不请求生成模型。JSON/Markdown/DOCX 共用冻结内容，但 IO01 需要修复才能满足文字一致性。
- 服务端原件、任务、版本与下载执行归属检查，前端隐藏按钮不是唯一授权手段。

本审查没有真实浏览器键盘/视觉测试，也没有用 Word 打开或渲染代表性 DOCX；这些不能由 JS 语法与 ZIP/XML 测试替代。教师专业评阅与真实模型验证不在本次离线审查范围。修复 IO01、IO02 后需独立复跑触发场景再关闭发现。

以上独立复跑现已完成，关闭的仅是 IO01、IO02；视觉与专业验证缺口仍保持原有边界。
