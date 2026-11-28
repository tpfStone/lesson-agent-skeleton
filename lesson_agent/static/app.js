"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = "lesson-studio-token";
  const state = { token: "", meta: null, tasks: [], current: null, selectedVersion: null, mode: "new", base: null, upload: null, sources: [], poll: null, busy: false, formKey: null, fingerprint: null, rendered: "", refreshGeneration: 0, uploadGeneration: 0 };
  const runLabels = { queued: "等待开始", running: "执行中", waiting_input: "等待补充", completed: "执行完成", stopped: "已停止", failed: "执行失败", cancelled: "已取消", interrupted: "执行中断" };
  const checkLabels = { not_checked: "尚未检查", incomplete: "检查未完成", issues_found: "发现待处理问题", checks_satisfied: "适用检查已满足", satisfied: "适用检查已满足", needs_review: "需要复核" };
  const teacherLabels = { not_reviewed: "尚未确认", confirmed: "教师已确认", confirmed_suitable: "教师已确认适用" };
  const verdictLabels = { satisfied: "满足", unsatisfied: "未满足", undetermined: "无法判断", not_applicable: "不适用" };
  const fieldLabels = { text: "正文", question: "教师提问", teacher_action: "教师行动", student_task: "学生任务", expected_output: "预期产出", feedback: "反馈行动", support: "学习支持", minutes: "分钟数", session: "所属课时", resources: "资源", depends_on: "活动依赖", goal_ids: "目标关联", evidence_ids: "证据关联" };
  const stageLabels = { queued: "等待开始", prepare: "整理教学资料", context: "整理教学条件", route: "确定工作范围", blueprint: "设计目标与活动", blueprint_review: "检查教学设计", draft: "展开教案正文", patch: "调整指定内容", review: "核对内容与教学", reviewing: "核对内容与教学", revision: "检查与修改", revise: "检查与修改", commit: "保存候选稿", delivery: "整理结果", export: "生成下载文件", complete: "结果已整理", completed: "结果已整理", waiting_input: "等待教师补充" };
  const dimensions = { R1: "内容与依据", R2: "目标、活动与证据", R3: "当前要求与保留", R4: "实施与学习支持" };
  const supportLabels = { paragraphs: "普通段落", simple_tables: "简单表格", images: "图片", equations: "公式", textboxes: "文本框", complex_tables: "复杂表格", comments: "批注", revisions: "修订", headers_footers: "页眉页脚", hyperlinks: "超链接", embedded_objects: "嵌入对象", fields: "文档域", formatting: "排版格式", automatic_numbering: "自动编号", unknown_content: "其他内容" };
  const supportStates = { supported_exact_text: "支持提取段落文字；有损失时另行说明", supported_exact_cell_values: "支持提取单元格文字；有损失时另行说明", unsupported_no_ocr: "不提取图片文字", unsupported: "暂不提取", unsupported_not_accepted_or_rejected: "不自动接受或拒绝修订", display_text_only_never_followed: "仅保留显示文字，不访问链接", unsupported_never_executed: "不提取或执行嵌入对象", cached_display_only_never_evaluated: "仅保留已有显示文字，不更新文档域", not_preserved_in_normalized_content: "整理后的内容不保留原排版", unsupported_no_invented_number_labels: "不猜测或补写编号", unsupported_reported_by_locator: "不提取，并在损失列表标明位置" };
  const reasonLabels = { requirements_satisfied: "本次适用检查已满足，请教师继续核对。", draft_requires_review: "稿件已生成，仍有需要教师复核的事项。", revision_stagnation: "连续修改未解决目标问题，已停止自动修订。", revision_limit: "已达到自动修订轮次上限。", content_oscillation_or_no_change: "内容重复或来回变化，已停止自动修订。", teacher_cancelled: "教师已取消任务。", teacher_cancelled_or_lease_lost: "任务已取消或原后台执行权已失效。", worker_interrupted: "后台执行中断，已有记录与用量保留。", task_deadline: "已达到任务活跃执行时限。", input_updated: "补充条件已保存，等待继续。", workflow_finished: "本次执行结束。" };
  const active = (status) => ["queued", "running"].includes(status);
  const label = (map, value, fallback = "待记录") => map[value] || value || fallback;
  const lines = (value) => value.split(/\r?\n/).map((v) => v.trim()).filter(Boolean);
  const asText = (value) => typeof value === "string" ? value : value == null ? "（无）" : JSON.stringify(value, null, 2);
  const shortId = (value) => value ? value.slice(0, 20) + (value.length > 20 ? "…" : "") : "无";
  const uid = () => globalThis.crypto?.randomUUID ? crypto.randomUUID() : `ui-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  function element(tag, text, className) { const node = document.createElement(tag); if (text !== undefined && text !== null) node.textContent = String(text); if (className) node.className = className; return node; }
  function button(text, fn, className = "", id = "") { const node = element("button", text, className); node.type = "button"; if (id) node.id = id; node.addEventListener("click", fn); return node; }
  function appendList(parent, values, className = "compact-list") { const list = element("ul", null, className); values.forEach((v) => list.append(element("li", asText(v)))); parent.append(list); }
  function badge(text, warning = false) { return element("span", text, `badge${warning ? " warning" : ""}`); }
  function tell(message) { $("live-message").textContent = message; }
  function globalError(error) { $("global-error").textContent = error.message || String(error); $("global-error").hidden = false; }
  function clearError() { $("global-error").textContent = ""; $("global-error").hidden = true; }
  function fieldError(id, message) { const input = $(id); if (input) input.setAttribute("aria-invalid", "true"); const output = $(`${id}-error`); if (output) output.textContent = message; }
  function clearFields() { document.querySelectorAll(".field-error").forEach((n) => { n.textContent = ""; }); document.querySelectorAll("[aria-invalid]").forEach((n) => n.removeAttribute("aria-invalid")); }
  class ApiError extends Error { constructor(message, detail, status) { super(message); this.detail = detail; this.status = status; } }
  async function api(path, options = {}) {
    const { raw = false, body, ...rest } = options;
    const headers = new Headers(rest.headers || {});
    const requestToken = state.token;
    headers.set("Authorization", `Bearer ${requestToken}`);
    if (body !== undefined && !raw) headers.set("Content-Type", "application/json");
    let response;
    try { response = await fetch(path, { ...rest, headers, body: body === undefined ? undefined : raw ? body : JSON.stringify(body), cache: "no-store", credentials: "same-origin" }); }
    catch (_) { throw new ApiError("无法连接本地服务。任务可能仍在后台运行，请恢复连接后刷新历史，避免重复新建。", null, 0); }
    if (requestToken !== state.token) throw new ApiError("会话已切换，请重新执行当前操作。", null, 409);
    if (!response.ok) {
      let payload; try { payload = await response.json(); } catch (_) { payload = {}; }
      const detail = payload.detail || payload.error;
      let message = typeof detail === "string" ? detail : payload.message || `请求未完成（${response.status}）`;
      if (Array.isArray(detail)) message = detail.map((d) => `${(d.loc || []).join(" / ")}: ${d.msg || "输入无效"}`).join("\n");
      if (response.status === 401) message = "访问令牌无效或已过期，请重新登录。";
      throw new ApiError(message, detail, response.status);
    }
    if (options.download) return response.blob();
    if (response.status === 204) return null;
    return response.json();
  }
  function showApiFields(error) {
    if (Array.isArray(error.detail)) {
      const names = { subject: "subject", grade: "grade", topic: "topic", session_minutes: "session-minutes", intent: "intent", allowed_paths: "scope", source_id: "upload" };
      error.detail.forEach((d) => { const field = [...(d.loc || [])].reverse().find((name) => names[name]); if (field) fieldError(names[field], d.msg || "请检查输入"); });
    }
    globalError(error);
  }
  function stopPolling() { clearTimeout(state.poll); state.poll = null; }
  function resetPrivateState() {
    stopPolling(); state.uploadGeneration += 1; state.refreshGeneration += 1; state.current = null; state.tasks = []; state.base = null; state.upload = null; state.sources = []; state.selectedVersion = null; state.rendered = ""; state.formKey = null; state.fingerprint = null;
    ["task-list", "scope-list", "base-summary", "upload-status", "task-overview", "waiting-panel", "preview-panel", "changes-panel", "versions-panel", "review-panel", "exports-panel", "usage-panel", "notices"].forEach((id) => $(id).replaceChildren());
    $("task-form").reset(); $("docx-file").value = ""; clearError(); clearFields();
  }
  function logout() {
    state.token = ""; try { sessionStorage.removeItem(TOKEN_KEY); } catch (_) {}
    resetPrivateState(); $("workspace").hidden = true; $("login").hidden = false; $("access-token").value = ""; $("access-token").focus();
  }
  async function login(token) {
    state.token = token;
    const meta = await api("/api/meta"); state.meta = meta;
    try { sessionStorage.setItem(TOKEN_KEY, token); } catch (_) {}
    $("access-token").value = ""; $("login-error").textContent = ""; $("login").hidden = true; $("workspace").hidden = false;
    renderMeta(); await loadTasks();
    const match = location.hash.match(/^#task=(.+)$/);
    if (match) await openTask(decodeURIComponent(match[1])); else showComposer("new");
  }
  function renderMeta() {
    $("provider").replaceChildren();
    (state.meta.providers || []).forEach((p) => { const opt = element("option", `${p.id} · ${p.mode === "real" ? "真实模型" : "离线模拟"}`); opt.value = p.id; $("provider").append(opt); });
    $("profile").replaceChildren();
    (state.meta.profiles || []).forEach((p) => { const opt = element("option", p.label || p.id); opt.value = `${p.id}@${p.version}`; $("profile").append(opt); });
    $("notices").replaceChildren(); (state.meta.notices || []).forEach((n) => $("notices").append(element("p", asText(n))));
    const limits = state.meta.upload_limits || {};
    const bytes = limits.max_bytes || limits.max_file_bytes || limits.max_upload_bytes;
    $("upload-boundary").textContent = "支持 DOCX 普通段落与可解析表格。图片文字、公式、文本框、批注及修订可能无法提取；解析后会显示具体损失。" + (bytes ? ` 单文件最大 ${(bytes / 1024 / 1024).toFixed(0)} MB。` : "");
    providerNotice();
  }
  function providerNotice() { const provider = (state.meta?.providers || []).find((p) => p.id === $("provider").value); $("provider-notice").textContent = provider?.mode === "real" ? "真实模型会处理本次教学输入与选定原稿。请仅提交已获授权的资料，并设置费用上限。" : "当前为离线模拟，用于验证操作流程；输出与模拟检查不代表真实教学质量。"; }
  async function loadTasks() { const data = await api("/api/tasks"); state.tasks = data.tasks || []; renderHistory(); }
  function renderHistory() {
    const list = $("task-list"); list.replaceChildren();
    if (!state.tasks.length) list.append(element("p", "还没有任务，从一份新教案开始。", "help"));
    state.tasks.forEach((task) => {
      const conditions = task.task?.conditions || task.task || {};
      const item = button("", () => openTask(task.run_id).catch(globalError), `task-item${state.current === task.run_id ? " current" : ""}`);
      item.append(element("strong", conditions.topic || "未命名教案"), element("small", `${label(runLabels, task.status)} · ${conditions.subject || ""}`));
      if (state.current === task.run_id) item.setAttribute("aria-current", "page"); list.append(item);
    });
  }
  function showComposer(mode, base = null) {
    stopPolling(); state.uploadGeneration += 1; state.current = null; state.selectedVersion = null; state.rendered = ""; state.mode = mode; state.base = base; state.upload = null; state.formKey = null; state.fingerprint = null; state.sources = [];
    $("docx-file").disabled = false; $("submit-task").disabled = false;
    $("task-form").reset(); $("scope-list").replaceChildren(); $("upload-status").replaceChildren(); $("docx-file").value = ""; clearError(); clearFields();
    $("composer").hidden = false; $("task-view").hidden = true; $("upload-panel").hidden = mode !== "upload_optimize"; $("optimization-panel").hidden = mode === "new";
    $("history-mode").hidden = mode !== "history_optimize";
    [["mode-new", mode === "new"], ["mode-upload", mode === "upload_optimize"]].forEach(([id, selected]) => { $(id).classList.toggle("selected", selected); $(id).setAttribute("aria-pressed", String(selected)); });
    $("page-title").textContent = mode === "new" ? "开始一份新教案" : mode === "upload_optimize" ? "从原稿继续备课" : "从指定版本继续优化";
    $("submit-task").textContent = mode === "new" ? "生成教案 →" : "按已选范围优化 →";
    $("base-summary").textContent = mode === "upload_optimize" ? "尚未选择原件。上传后请确认解析内容，再指定修改范围。" : "";
    if (base) { fillConditions(base.content.conditions); state.sources = base.content.conditions.sources || []; $("base-summary").textContent = `基础版本：${base.version_id}。本次优化将从此版本开始，保留明确父子关系。`; renderScope(base.content.blocks, $("scope-list")); }
    if (mode !== "history_optimize") history.replaceState(null, "", "#new");
    renderHistory(); providerNotice();
  }
  function fillConditions(c) { $("subject").value = c.subject || ""; $("grade").value = c.grade || ""; $("topic").value = c.topic || ""; $("session-minutes").value = (c.session_minutes || [45]).join(","); $("learner-information").value = c.learner_information || ""; $("resources").value = (c.resources || []).join("\n"); $("requirements").value = (c.requirements || []).join("\n"); }
  function parseMinutes(text) { const parts = text.split(/[,，]/).map((s) => s.trim()); if (!parts.length || parts.length > 12 || parts.some((s) => !/^\d+$/.test(s) || Number(s) < 10 || Number(s) > 180)) throw new Error("请填写 1–12 个课时，每课时 10–180 分钟，使用逗号分隔。"); return parts.map(Number); }
  function collectConditions() {
    let invalid = false;
    ["subject", "grade", "topic"].forEach((id) => { if (!$(id).value.trim()) { fieldError(id, "请填写此项。"); invalid = true; } });
    let minutes; try { minutes = parseMinutes($("session-minutes").value); } catch (error) { fieldError("session-minutes", error.message); invalid = true; }
    if (invalid) { document.querySelector("[aria-invalid=true]")?.focus(); return null; }
    return { subject: $("subject").value.trim(), grade: $("grade").value.trim(), topic: $("topic").value.trim(), session_minutes: minutes, learner_information: $("learner-information").value.trim() || null, resources: lines($("resources").value).length ? lines($("resources").value) : null, requirements: lines($("requirements").value), sources: state.sources };
  }
  function leafFields(block, index) {
    const values = [];
    ["text", "teacher_action", "student_task", "question", "expected_output", "feedback", "support", "minutes", "session"].forEach((key) => {
      if (key in block && (block.kind === "activity" || ["text"].includes(key))) values.push({ path: `/blocks/${index}/${key}`, label: fieldLabels[key], value: block[key] });
    });
    (block.rows || []).forEach((row, r) => row.forEach((value, c) => values.push({ path: `/blocks/${index}/rows/${r}/${c}`, label: `表格第 ${r + 1} 行 / 第 ${c + 1} 列`, value })));
    ["resources", "depends_on", "goal_ids", "evidence_ids"].forEach((key) => (block[key] || []).forEach((value, n) => values.push({ path: `/blocks/${index}/${key}/${n}`, label: `${fieldLabels[key]} ${n + 1}`, value })));
    return values;
  }
  function renderScope(blocks, container, allowed = [], protections = []) {
    container.replaceChildren();
    if (!blocks.length) { container.append(element("p", "没有可可靠定位的内容，暂不能开始改写。", "help")); return; }
    blocks.forEach((block, index) => {
      const group = element("details", null, "scope-block"); if (index === 0) group.open = true;
      group.append(element("summary", `${index + 1}. ${block.text?.slice(0, 64) || block.source_locator || block.block_id} · ${block.kind === "table" ? "表格" : block.kind === "activity" ? "教学活动" : "原文"}`));
      if (block.source_locator) group.append(element("p", `原文定位：${block.source_locator}`, "source-note"));
      leafFields(block, index).forEach((field) => {
        const row = element("div", null, "scope-row"); row.append(element("strong", field.label), element("p", field.value === "" ? "（空白）" : asText(field.value), "scope-text"));
        const controls = element("div", null, "scope-controls"); const checkLine = element("div", null, "check-line");
        const check = element("input"); check.type = "checkbox"; check.id = uid(); check.dataset.path = field.path; check.checked = allowed.includes(field.path); check.className = "allowed-path";
        const checkLabel = element("label", "允许修改此项"); checkLabel.htmlFor = check.id; checkLine.append(check, checkLabel);
        const protectionBox = element("div"); const select = element("select"); select.className = "protection-kind"; select.dataset.path = field.path; select.id = uid(); select.setAttribute("aria-label", `${field.label}的保留方式`);
        [["", "不另设保护"], ["exact", "原样保留"], ["structure", "结构保留"], ["semantic", "语义保留"]].forEach(([value, text]) => { const option = element("option", text); option.value = value; select.append(option); });
        const prior = protections.find((p) => p.path === field.path); if (prior) select.value = prior.kind;
        protectionBox.append(select); controls.append(checkLine, protectionBox); row.append(controls, element("div", field.path, "scope-path")); group.append(row);
      }); container.append(group);
    });
  }
  function scopeValues(container) { return { allowed_paths: [...container.querySelectorAll(".allowed-path:checked")].map((n) => n.dataset.path), protections: [...container.querySelectorAll(".protection-kind")].filter((n) => n.value).map((n) => ({ kind: n.value, path: n.dataset.path, description: "教师在已展示内容中明确选择" })) }; }
  async function uploadFile() {
    const generation = ++state.uploadGeneration;
    const file = $("docx-file").files[0]; state.upload = null; $("upload-status").replaceChildren(); $("scope-list").replaceChildren(); $("upload-error").textContent = "";
    if (!file) return;
    if (!/\.docx$/i.test(file.name)) { fieldError("upload", "请上传 DOCX 文件；旧 DOC 与 PDF 暂不支持。"); return; }
    const maxBytes = state.meta.upload_limits?.max_bytes || state.meta.upload_limits?.max_file_bytes || state.meta.upload_limits?.max_upload_bytes;
    if (maxBytes && file.size > maxBytes) { fieldError("upload", "文件超过本地服务配置的上传上限。"); return; }
    $("docx-file").disabled = true; $("submit-task").disabled = true; $("upload-status").textContent = "正在解析原稿，请稍候…";
    try {
      const parsed = await api("/api/uploads", { method: "POST", body: file, raw: true, headers: { "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "X-Filename": encodeURIComponent(file.name) } });
      if (generation !== state.uploadGeneration || state.mode !== "upload_optimize") return;
      state.upload = parsed; $("upload-status").replaceChildren(element("p", `已保存原件：${parsed.filename}`, "help"));
      $("base-summary").textContent = `原件：${parsed.filename}；原件标识：${parsed.source_id}。原文件将保持不变。`;
      const support = Object.entries(parsed.support || {}); if (support.length) { const detail = element("details", null, "details-box"); detail.append(element("summary", "查看各类内容支持情况")); appendList(detail, support.map(([key, value]) => `${supportLabels[key] || "其他内容"}：${supportStates[value] || "支持情况待核对，请查看解析损失"}`)); $("upload-status").append(detail); }
      if (parsed.losses?.length) { const loss = element("div", null, "upload-losses"); loss.append(element("h3", "请先核对解析损失")); appendList(loss, parsed.losses); $("upload-status").append(loss); }
      else $("upload-status").append(element("p", "解析器未报告损失；仍请核对原稿与下方定位内容。", "help"));
      renderScope(parsed.blocks || [], $("scope-list")); tell("原稿已解析，请选择允许修改的内容。");
    } catch (error) { if (generation === state.uploadGeneration) { $("upload-status").replaceChildren(); fieldError("upload", error.message); } }
    finally { if (generation === state.uploadGeneration) { $("docx-file").disabled = false; $("submit-task").disabled = false; } }
  }
  async function submitTask(event) {
    event.preventDefault(); if (state.busy) return; clearError(); clearFields();
    const conditions = collectConditions(); if (!conditions) return;
    const task = { mode: state.mode, conditions, intent: $("intent").value.trim(), ...scopeValues($("scope-list")), restructure: $("restructure").checked, design_change_authorized: $("design-authorized").checked };
    if (task.design_change_authorized) task.allowed_paths = [...new Set([...task.allowed_paths, "/blocks", "/blueprint"])];
    if (state.mode !== "new" && !task.intent) { fieldError("intent", "请说明本次要优化什么。"); $("intent").focus(); return; }
    if (state.mode === "history_optimize") task.base_version_id = state.base.version_id;
    if (state.mode === "upload_optimize") { if (!state.upload) { fieldError("upload", "请先上传并核对原件。"); return; } task.source_id = state.upload.source_id; }
    if (state.mode !== "new" && !task.allowed_paths.length && !task.design_change_authorized) { fieldError("scope", "请选择允许修改的内容，或明确授权教学设计调整。"); return; }
    const selectedProfile = (state.meta.profiles || []).find((p) => `${p.id}@${p.version}` === $("profile").value);
    if (!selectedProfile || !$("provider").value) { globalError(new Error("没有可用的模型或教学配置，请联系管理员。")); return; }
    const amount = Number($("budget-amount").value); if (!Number.isFinite(amount) || amount < 0) { globalError(new Error("费用上限必须是大于或等于 0 的有限金额。")); $("budget-amount").focus(); return; }
    const config = { provider: $("provider").value, profile_id: selectedProfile.id, profile_version: selectedProfile.version, budgets: amount > 0 ? { [$("budget-currency").value]: amount } : {} };
    const fingerprint = JSON.stringify({ task, config }); if (fingerprint !== state.fingerprint) { state.fingerprint = fingerprint; state.formKey = uid(); }
    state.busy = true; $("submit-task").disabled = true; $("submit-task").textContent = "正在提交…";
    try { const result = await api("/api/tasks", { method: "POST", body: { task, config, idempotency_key: state.formKey } }); await loadTasks(); await openTask(result.run_id); tell("任务已提交，后台开始处理。"); }
    catch (error) { showApiFields(error); }
    finally { state.busy = false; $("submit-task").disabled = false; $("submit-task").textContent = state.mode === "new" ? "生成教案 →" : "按已选范围优化 →"; }
  }
  async function openTask(runId) {
    stopPolling(); state.current = runId; state.selectedVersion = null; state.rendered = ""; clearError();
    $("composer").hidden = true; $("task-view").hidden = false; $("page-title").textContent = "查看教案与检查结果";
    history.replaceState(null, "", `#task=${encodeURIComponent(runId)}`); renderHistory();
    $("task-overview").replaceChildren(element("p", "正在读取任务…", "help"));
    ["preview-panel", "changes-panel", "versions-panel", "review-panel", "exports-panel", "usage-panel", "waiting-panel"].forEach((id) => $(id).replaceChildren());
    await refreshTask(runId);
  }
  async function refreshTask(runId) {
    stopPolling(); const generation = ++state.refreshGeneration;
    try {
      const data = await api(`/api/tasks/${encodeURIComponent(runId)}`); if (state.current !== runId || generation !== state.refreshGeneration) return;
      const fingerprint = JSON.stringify(data); if (fingerprint !== state.rendered) { renderTask(data); state.rendered = fingerprint; }
      const listed = state.tasks.find((t) => t.run_id === runId); if (listed) { Object.assign(listed, { status: data.status, check_status: data.check_status }); renderHistory(); }
      if (active(data.status)) state.poll = setTimeout(() => refreshTask(runId), 2000);
    } catch (error) { if (state.current === runId && generation === state.refreshGeneration) { globalError(error); if (error.status === 0) state.poll = setTimeout(() => refreshTask(runId), 5000); } }
  }
  async function taskAction(runId, action, body = {}) { try { clearError(); await api(`/api/tasks/${encodeURIComponent(runId)}/${action}`, { method: "POST", body }); state.rendered = ""; await loadTasks(); await refreshTask(runId); } catch (error) { globalError(error); } }
  function renderTask(data) {
    const focusId = document.activeElement?.id;
    const delivery = data.delivery; const versions = data.versions || [];
    let version = versions.find((v) => v.version_id === state.selectedVersion) || delivery?.version || versions[versions.length - 1];
    if (version) state.selectedVersion = version.version_id;
    $("page-title").textContent = data.task?.conditions?.topic || "查看教案与检查结果";
    renderOverview(data, version); renderWaiting(data); renderVersions(data, version); renderPreview(version, data); renderChanges(version); renderReviews(data, version); renderExports(data); renderUsage(data);
    if (focusId && $(focusId)) $(focusId).focus({ preventScroll: true });
  }
  function renderOverview(data, version) {
    const root = $("task-overview"); root.replaceChildren(); const box = element("div", null, "overview");
    const heading = element("div", null, "overview-title"); const title = element("div"); const stage = label(stageLabels, data.stage, label(runLabels, data.status));
    title.append(element("h2", stage));
    const mode = data.delivery?.model_mode || (state.meta?.providers || []).find((p) => p.id === data.config?.provider)?.mode;
    const description = mode === "real" ? "真实模型运行；请继续核对教学适用性。" : mode === "simulated" ? "离线模拟运行；检查结果仅用于验证系统流程。" : "执行来源待记录；教学适用性需要教师核对。";
    title.append(element("p", description, "help")); heading.append(title, badge(label(runLabels, data.status), !["completed"].includes(data.status))); box.append(heading);
    const status = element("div", null, "status-grid");
    [["执行状态", label(runLabels, data.status)], ["检查状态", label(checkLabels, data.check_status)], ["教师确认", label(teacherLabels, data.teacher_status || data.delivery?.teacher_status)]].forEach(([name, value]) => { const cell = element("div", null, "status-cell"); cell.append(element("span", name), element("strong", value)); status.append(cell); }); box.append(status);
    if (data.reason) box.append(element("p", `当前说明：${reasonLabels[data.reason] || data.reason}`, "help"));
    if (data.task?.base_version_id) box.append(element("p", `本次指定基础版本：${data.task.base_version_id}`, "version-id"));
    if (data.route) box.append(element("p", `执行方式：${{ standard: "普通新建", local_patch: "局部优化", complex: "复杂教学设计" }[data.route.path] || data.route.path}${data.route.variant === "single_call_experiment" ? " · 单次生成实验（正文生成前未独立检查蓝图）" : ""}`, "help"));
    const actions = element("div", null, "actions");
    actions.append(button("刷新进度", () => { stopPolling(); refreshTask(data.run_id); }, "", "refresh-current"));
    if (["queued", "running", "waiting_input"].includes(data.status)) actions.append(button("取消任务", () => taskAction(data.run_id, "cancel"), "", "cancel-current"));
    if (data.delivery && !active(data.status) && !String(data.teacher_status || "").startsWith("confirmed")) actions.append(button("我已核对并确认适用", () => { if (confirm("确认已亲自核对本次交付版本，并认为它适用于你的教学条件？此操作会记录教师确认。")) taskAction(data.run_id, "confirm"); }, "", "confirm-current"));
    if (!active(data.status)) actions.append(button("删除此任务", async () => { if (!confirm("删除本任务及关联成果？此操作不代表已有备份中的副本也被删除。")) return; try { await api(`/api/tasks/${encodeURIComponent(data.run_id)}`, { method: "DELETE" }); await loadTasks(); showComposer("new"); tell("任务已删除。"); } catch (error) { globalError(error); } }, "danger", "delete-current"));
    box.append(actions); root.append(box);
  }
  function renderVersions(data, selected) {
    const root = $("versions-panel"); root.replaceChildren(element("h2", "历史版本"));
    if (!(data.versions || []).length) { root.append(element("p", "尚未保存候选稿。", "help")); return; }
    data.versions.forEach((version, index) => {
      const row = element("div", null, `version-row${selected?.version_id === version.version_id ? " active" : ""}`);
      row.append(element("p", `版本 ${index + 1}${data.delivery?.version.version_id === version.version_id ? " · 本次交付" : ""}`), element("div", version.version_id, "version-id"));
      if (version.parent_version_id) row.append(element("small", `基础版本：${shortId(version.parent_version_id)}`, "muted"));
      const actions = element("div", null, "actions"); actions.append(button("查看此版本", () => { state.selectedVersion = version.version_id; renderTask(data); }, "", `view-${index}`), button("以此版本优化", () => { showComposer("history_optimize", version); $("intent").focus(); }, "", `optimize-${index}`)); row.append(actions); root.append(row);
    });
  }
  function renderPreview(version, data) {
    const root = $("preview-panel"); root.replaceChildren(element("div", "教案预览", "section-label"));
    if (!version) { const empty = element("div", null, "empty-state"); empty.append(element("strong", active(data.status) ? "正在准备第一份稿件" : "本次暂无可交付稿件"), element("p", active(data.status) ? "稿件保存后会出现在这里，检查状态将单独更新。" : "请查看任务说明，补充必要条件或重新发起任务。")); root.append(empty); return; }
    const content = version.content; root.append(element("h2", content.conditions.topic), element("div", `当前查看：${version.version_id}`, "version-id"));
    const meta = element("div", null, "metadata"); [content.conditions.subject, content.conditions.grade, `${content.conditions.session_minutes.length} 课时 · ${content.conditions.session_minutes.join(" + ")} 分钟`].forEach((v) => meta.append(element("span", v))); root.append(meta);
    if (data.delivery?.version.version_id !== version.version_id) root.append(element("p", "正在查看历史候选稿；下方检查仅显示与此版本匹配的报告，下载区仍对应本次冻结交付。", "help"));
    if (content.blueprint) { const details = element("details", null, "details-box"); details.append(element("summary", "教学目标与学习证据")); appendList(details, content.blueprint.goals.map((g) => `${g.description}；可观察表现：${g.observable_performance}`)); content.blueprint.evidence.forEach((e) => { const p = element("p", `${e.task}\n判断标准：${e.criterion}\n反馈行动：${e.feedback}`, "content-field"); details.append(p); }); root.append(details); }
    content.blocks.forEach((block, index) => {
      const section = element("article", null, "preview-block");
      if (block.kind === "activity") { section.append(element("div", `第 ${block.session} 课时 · ${block.minutes} 分钟`, "section-label"), element("h3", block.text || `活动 ${index + 1}`)); }
      else if (block.kind === "heading") section.append(element("h3", block.text));
      else if (block.text) section.append(element("p", block.text));
      ["teacher_action", "student_task", "question", "expected_output", "feedback", "support"].forEach((key) => { if (block[key]) { const field = element("div", null, "content-field"); field.append(element("strong", fieldLabels[key]), document.createTextNode(block[key])); section.append(field); } });
      if (block.rows?.length) { const wrap = element("div", null, "table-scroll"); const table = element("table"); const caption = element("caption", block.source_locator || `教案表格 ${index + 1}`, "sr-only"); table.append(caption); const tbody = element("tbody"); block.rows.forEach((cells) => { const row = element("tr"); cells.forEach((cell) => row.append(element("td", cell))); tbody.append(row); }); table.append(tbody); wrap.append(table); section.append(wrap); }
      if (block.source_locator) section.append(element("div", `原文定位：${block.source_locator}`, "source-note")); root.append(section);
    });
    const gaps = [...new Set([...(content.assumptions || []), ...(content.source_gaps || [])])];
    if (gaps.length) { root.append(element("h3", "采用的假设与资料缺口")); appendList(root, gaps); }
  }
  function renderChanges(version) {
    const root = $("changes-panel"); root.replaceChildren(element("h2", "实际修改"));
    if (!version?.changes?.length) { root.append(element("p", version?.parent_version_id ? "此版本未记录可显示的差异。" : "这是新建稿件，没有基础版本差异。", "help")); return; }
    root.append(element("p", "差异说明内容发生了什么变化；问题是否解决，以对应版本的后续检查为准。", "help"));
    version.changes.forEach((change) => { const item = element("div", null, "change-item"); item.append(element("div", change.path, "version-id"), element("p", change.reason, "help")); const values = element("div", null, "change-values"); [["修改前", change.before], ["修改后", change.after]].forEach(([title, value]) => { const cell = element("div"); cell.append(element("strong", title), document.createTextNode(asText(value))); values.append(cell); }); item.append(values); root.append(item); });
  }
  function renderReviews(data, version) {
    const root = $("review-panel"); root.replaceChildren(element("h2", "检查与待复核"));
    if (!version) { root.append(element("p", "正文保存后才能开始相应检查。", "help")); return; }
    const reports = [...(data.reports || []), ...(data.delivery?.reports || [])];
    const seen = new Set(); const matched = reports.filter((r) => r.version_id === version.version_id && r.content_hash === version.content_hash).filter((r) => { const key = JSON.stringify(r); if (seen.has(key)) return false; seen.add(key); return true; });
    Object.entries(dimensions).forEach(([dimension, name]) => {
      const group = element("details", null, "review-group"); const items = matched.flatMap((r) => r.items || []).filter((item) => item.dimension === dimension);
      const problematic = items.some((item) => ["unsatisfied", "undetermined"].includes(item.verdict));
      const summary = element("summary"); summary.append(element("span", name), badge(items.length ? `${items.length} 项记录` : "尚无报告", !items.length || problematic)); group.append(summary);
      if (!items.length) group.append(element("p", "此维度没有与当前版本匹配的检查结果，不能视为通过。", "help"));
      items.forEach((item) => { const row = element("div", null, "review-item"); row.append(badge(label(verdictLabels, item.verdict), ["unsatisfied", "undetermined"].includes(item.verdict)), element("p", item.reason), element("small", `${item.rule_id} · ${item.blocking ? "影响通过判定" : "保留说明"}`)); if (item.applicability_reason) row.append(element("p", `适用性：${item.applicability_reason}`)); if (item.suggested_action) row.append(element("p", `建议：${item.suggested_action}`)); if (item.target_paths?.length) row.append(element("p", `定位：${item.target_paths.join("、")}`, "version-id")); if (item.required_information?.length) appendList(row, item.required_information); group.append(row); }); root.append(group);
    });
    const unresolved = data.delivery?.version.version_id === version.version_id ? data.delivery.unresolved || [] : [];
    const uncovered = matched.flatMap((r) => r.uncovered || []);
    if (unresolved.length || uncovered.length) { root.append(element("h3", "保留待复核事项")); appendList(root, [...new Set([...unresolved, ...uncovered])]); }
  }
  function renderExports(data) {
    const root = $("exports-panel"); root.replaceChildren(element("h2", "下载交付文件"));
    if (!data.delivery) { root.append(element("p", "任务尚未冻结交付快照，暂未提供下载。", "help")); return; }
    root.append(element("p", `文件均对应交付版本 ${shortId(data.delivery.version.version_id)}`, "help"));
    ["json", "md", "docx"].forEach((format) => {
      const entry = (data.exports || []).find((e) => e.format === format); const row = element("div", null, "export-row"); const text = element("div"); text.append(element("strong", { json: "JSON", md: "Markdown", docx: "Word / DOCX" }[format]), element("small", entry?.status === "succeeded" ? "文件已就绪" : entry?.status === "failed" ? "生成失败" : "尚未生成")); row.append(text);
      if (entry?.status === "succeeded") row.append(button("下载", () => download(data.run_id, format), "", `download-${format}`));
      else if (!active(data.status)) row.append(button(entry?.status === "failed" ? "重试导出" : "生成文件", () => taskAction(data.run_id, `exports/${format}`), "", `export-${format}`));
      root.append(row); if (entry?.error) root.append(element("p", entry.error, "error"));
    }); root.append(element("p", "重试某个格式只重新导出冻结稿，不重新生成教案。", "help"));
  }
  async function download(runId, format) { try { const blob = await api(`/api/tasks/${encodeURIComponent(runId)}/exports/${format}`, { download: true }); const url = URL.createObjectURL(blob); const link = element("a"); link.href = url; link.download = `lesson-${runId}.${format}`; document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); } catch (error) { globalError(error); } }
  function renderUsage(data) {
    const root = $("usage-panel"); root.replaceChildren(element("h2", "执行记录")); const usage = data.usage || {}; const list = element("dl", null, "usage-list");
    const unknown = usage.unknown_cost_calls ?? usage.unknown_calls ?? (usage.by_currency ? Object.values(usage.by_currency).reduce((sum, group) => sum + (group.unknown_calls || 0), 0) : "待记录");
    const rows = [["模型调用", usage.model_calls ?? usage.calls ?? usage.call_count ?? "待记录"], ["未知用量调用", unknown]];
    if (usage.by_currency) Object.entries(usage.by_currency).forEach(([currency, value]) => { const title = currency === "SIMULATED" ? "模拟" : currency; if (typeof value === "object") { rows.push([`${title} 已知费用`, value.known_cost ?? "未知"], [`${title} 保留预留`, value.retained_reservations ?? "未知"]); } else rows.push([title, String(value)]); });
    else if (usage.actual_cost != null) rows.push(["已知费用", `${usage.actual_cost} ${usage.currency || "（币种见服务端账本）"}`]);
    rows.forEach(([name, value]) => list.append(element("dt", name), element("dd", value))); root.append(list);
    root.append(element("p", "未知用量不能当作零费用；模拟调用不证明真实费用或耗时。", "help"));
    if (data.events?.length) { const detail = element("details", null, "details-box"); detail.append(element("summary", "查看运行事件")); const events = data.events.map((e) => typeof e === "string" ? e : e.message || stageLabels[e.stage] || e.event || e.type || "状态更新"); appendList(detail, events.slice(-30)); root.append(detail); }
  }
  function renderWaiting(data) {
    const root = $("waiting-panel"); root.replaceChildren(); if (data.status !== "waiting_input") return;
    const form = element("form", null, "panel waiting-box"); form.append(element("h2", "补充条件后继续"), element("p", "请按当前说明补充条件。继续执行会沿用累计预算与修订次数，依赖已变条件的检查会重新执行。", "help"));
    const conditions = data.task.conditions; const inputs = {};
    [["subject", "科目", conditions.subject], ["grade", "年级", conditions.grade], ["topic", "课题", conditions.topic], ["session_minutes", "各课时分钟数", conditions.session_minutes.join(",")], ["learner_information", "已知学情", conditions.learner_information || ""], ["resources", "可用资源（每行一项）", (conditions.resources || []).join("\n")], ["requirements", "本次明确要求（每行一项）", (conditions.requirements || []).join("\n")]].forEach(([key, text, value]) => { const field = element("div", null, "field"); const input = element(["learner_information", "requirements", "resources"].includes(key) ? "textarea" : "input"); input.id = `resume-${key}`; input.value = value; const name = element("label", text); name.htmlFor = input.id; field.append(name, input); inputs[key] = input; form.append(field); });
    const boundary = element("details", null, "details-box"); boundary.append(element("summary", "调整允许修改范围与保护要求")); const scope = element("div", null, "scope-list"); boundary.append(scope); form.append(boundary);
    const base = (data.versions || []).find((v) => v.version_id === data.task.base_version_id) || (data.task.mode === "new" ? data.versions?.[0] : null);
    if (base) renderScope(base.content.blocks, scope, data.task.allowed_paths || [], data.task.protections || []);
    else { scope.append(element("p", "原件范围尚未载入，继续时保持现有范围与保护要求。", "help")); const path = data.task.base_version_id ? `/api/versions/${encodeURIComponent(data.task.base_version_id)}` : data.task.source_id ? `/api/uploads/${encodeURIComponent(data.task.source_id)}` : null; if (path) api(path).then((source) => { if (state.current === data.run_id && root.contains(form)) renderScope(source.content?.blocks || source.blocks, scope, data.task.allowed_paths || [], data.task.protections || []); }).catch((error) => { scope.append(element("p", error.message, "error")); }); }
    const authorization = element("div", null, "check-line"); const check = element("input"); check.type = "checkbox"; check.id = "resume-design"; check.checked = Boolean(data.task.design_change_authorized); const checkLabel = element("label", "允许按补充条件重做整体教学设计，范围包括全部正文活动、目标与学习证据（保留要求仍有效）"); checkLabel.htmlFor = check.id; authorization.append(check, checkLabel); form.append(authorization);
    const error = element("p", null, "error"); error.setAttribute("role", "alert"); const submit = element("button", "保存补充并继续", "primary"); submit.type = "submit"; form.append(error, submit);
    form.addEventListener("submit", async (event) => { event.preventDefault(); error.textContent = ""; let minutes; try { minutes = parseMinutes(inputs.session_minutes.value); if (["subject", "grade", "topic"].some((key) => !inputs[key].value.trim())) throw new Error("科目、年级与课题不能为空。"); } catch (err) { error.textContent = err.message; return; } const next = { ...conditions, subject: inputs.subject.value.trim(), grade: inputs.grade.value.trim(), topic: inputs.topic.value.trim(), session_minutes: minutes, learner_information: inputs.learner_information.value.trim() || null, resources: lines(inputs.resources.value).length ? lines(inputs.resources.value) : null, requirements: lines(inputs.requirements.value) }; const body = { conditions: next, design_change_authorized: check.checked }; if (scope.querySelector(".allowed-path")) Object.assign(body, scopeValues(scope)); if (check.checked) body.allowed_paths = [...new Set([...(body.allowed_paths || data.task.allowed_paths || []), "/blocks", "/blueprint"])]; submit.disabled = true; try { await api(`/api/tasks/${encodeURIComponent(data.run_id)}/resume`, { method: "POST", body }); state.rendered = ""; await loadTasks(); await refreshTask(data.run_id); } catch (err) { error.textContent = err.message; } finally { submit.disabled = false; } });
    root.append(form);
  }
  $("login-form").addEventListener("submit", async (event) => { event.preventDefault(); const submit = $("login-form").querySelector("button"); submit.disabled = true; $("login-error").textContent = ""; try { await login($("access-token").value.trim()); } catch (error) { logout(); $("login-error").textContent = error.message; } finally { submit.disabled = false; } });
  $("logout").addEventListener("click", logout);
  $("new-task").addEventListener("click", () => showComposer("new"));
  $("mode-new").addEventListener("click", () => showComposer("new"));
  $("mode-upload").addEventListener("click", () => showComposer("upload_optimize"));
  $("refresh-tasks").addEventListener("click", () => loadTasks().catch(globalError));
  $("provider").addEventListener("change", providerNotice);
  $("docx-file").addEventListener("change", uploadFile);
  $("task-form").addEventListener("submit", submitTask);
  window.addEventListener("hashchange", () => { if (!state.token) return; const match = location.hash.match(/^#task=(.+)$/); if (match) openTask(decodeURIComponent(match[1])).catch(globalError); else if (location.hash === "#new") showComposer("new"); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden && state.current) { stopPolling(); refreshTask(state.current); } });
  try { const saved = sessionStorage.getItem(TOKEN_KEY); if (saved) login(saved).catch((error) => { logout(); $("login-error").textContent = error.message; }); } catch (_) {}
})();
