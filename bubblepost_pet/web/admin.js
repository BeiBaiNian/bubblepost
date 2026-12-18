"use strict";

const themeIcons = document.querySelectorAll(".theme-icon");
function setTheme(light) {
  document.body.classList.toggle("light", light);
  for (const icon of themeIcons) icon.textContent = light ? "☾" : "☀";
}
function toggleTheme() {
  const light = !document.body.classList.contains("light");
  setTheme(light);
  try { localStorage.setItem("theme", light ? "light" : "dark"); } catch { /* 仅本页 */ }
}
try { setTheme(localStorage.getItem("theme") === "light"); } catch { setTheme(false); }

const memoryPageSize = document.getElementById("memory-page-size");
if (memoryPageSize) {
  const key = "memory-page-size";
  const url = new URL(location.href);
  // App WebView 关闭了 Cookie，优先沿用链接里的条数，首次进入时恢复本机偏好。
  if (!url.searchParams.has("page_size")) {
    try {
      const saved = localStorage.getItem(key);
      if (saved !== memoryPageSize.dataset.default && [...memoryPageSize.options].some(o => o.value === saved)) {
        url.searchParams.set("page_size", saved);
        location.replace(url);
      }
    } catch { /* 禁用存储时仍可用链接翻页。 */ }
  }
  memoryPageSize.addEventListener("change", () => {
    try { localStorage.setItem(key, memoryPageSize.value); } catch { /* 仅本次 */ }
    memoryPageSize.form.submit();
  });
}

const memoryForm = document.querySelector("#batchForm[data-selection]");
if (memoryForm) {
  const key = "memory-selection-v2-" + memoryForm.dataset.selection;
  const max = Number(memoryForm.dataset.max);
  const filtered = Number(memoryForm.dataset.filtered);
  const boxes = [...memoryForm.querySelectorAll(".mem-cb")];
  const all = document.getElementById("memory-select-all");
  const clear = document.getElementById("memory-clear");
  const compress = document.getElementById("memory-compress");
  const remove = document.getElementById("memory-delete");
  const countLabel = document.getElementById("memory-count");
  const hint = document.getElementById("memory-selection-hint");
  let selected = new Map();
  function restoreSelection() {
    try {
      selected = new Map(JSON.parse(sessionStorage.getItem(key) || "[]"));
    } catch { /* 禁用存储时仍可勾选本页。 */ }
    for (const box of boxes) box.checked = selected.has(box.value);
    updateSelection();
  }
  function updateSelection() {
    for (const box of boxes) {
      if (box.checked) selected.set(box.value, box.dataset.session);
      else selected.delete(box.value);
    }
    const count = boxes.filter(box => box.checked).length;
    all.disabled = !boxes.length;
    all.checked = count > 0 && count === boxes.length;
    all.indeterminate = count > 0 && !all.checked;
    clear.disabled = !selected.size;
    remove.disabled = !count;
    countLabel.textContent = `已选 ${selected.size} 条 · 本页 ${count} 条`;
    const sessions = new Set(selected.values());
    const total = selected.size || filtered;
    const label = !selected.size && filtered ? "浓缩全部筛选结果" : "浓缩为一条";
    compress.textContent = total ? `${label}（${total}）` : label;
    compress.setAttribute("aria-label", label);
    compress.disabled = total < 2 || total > max || sessions.size > 1 || sessions.has("");
    if (sessions.has("")) hint.textContent = "请先确认老数据的会话归属。";
    else if (sessions.size > 1) hint.textContent = "已选多个会话，请只勾选同一会话的记忆。";
    else if (total > max) hint.textContent = `每次最多浓缩 ${max} 条，请减少勾选或缩小筛选范围。`;
    else if (total === 1) hint.textContent = "至少需要 2 条记忆才能浓缩。";
    else hint.textContent = "";
    try {
      if (selected.size) sessionStorage.setItem(key, JSON.stringify([...selected]));
      else sessionStorage.removeItem(key);
    } catch { /* 仅保留内存中的选择。 */ }
  }
  restoreSelection();
  window.addEventListener("pageshow", event => { if (event.persisted) restoreSelection(); });
  all.addEventListener("change", () => {
    for (const box of boxes) box.checked = all.checked;
    updateSelection();
  });
  for (const box of boxes) box.addEventListener("change", updateSelection);
  clear.onclick = () => {
    selected.clear();
    for (const box of boxes) box.checked = false;
    updateSelection();
  };
  let compressing = false;
  memoryForm.addEventListener("submit", event => {
    compressing = event.submitter === compress;
    try { sessionStorage.removeItem(key); } catch { /* 无存储权限。 */ }
  });
  memoryForm.addEventListener("formdata", event => {
    if (!compressing) return;
    event.formData.delete("ids");
    for (const id of selected.keys()) event.formData.append("ids", id);
    compressing = false;
  });
}

function sizeChange(before, after) {
  if (before === after) return "字数不变";
  if (!before) return `增加 ${after} 字`;
  const ratio = (Math.abs(before - after) * 100 / before).toFixed(1);
  return (after < before ? "缩减 " : "增加 ") + ratio + "%";
}

const settings = document.querySelector(".compression-settings");
if (settings) {
  const target = document.getElementById("target-chars");
  const presets = settings.querySelectorAll("[data-target]");
  function updateTarget() {
    for (const button of presets) button.setAttribute("aria-pressed", button.dataset.target === target.value);
    document.getElementById("target-change").textContent = target.validity.valid
      ? "按目标" + sizeChange(Number(settings.dataset.before), target.valueAsNumber)
      : `请填写 1 至 ${target.max} 的整数`;
  }
  for (const button of presets) button.onclick = () => {
    target.value = button.dataset.target;
    updateTarget();
  };
  target.addEventListener("input", updateTarget);
  updateTarget();
}

const summaryText = document.getElementById("summary-text");
if (summaryText) {
  function updateSummary() {
    // 与 Python len 一样按 Unicode 码点计数，避免截掉含表情的完整句子。
    const count = [...summaryText.value.trim()].length;
    const {before, target, max} = summaryText.dataset;
    const error = !count ? "请填写浓缩正文。" : count > Number(max) ? `正文过长，请精简至 ${max} 字以内。` : "";
    summaryText.setCustomValidity(error);
    document.getElementById("summary-count").textContent = count + " 字 · " + sizeChange(Number(before), count);
    document.getElementById("summary-hint").textContent =
      error || (count > Number(target) ? "正文超出目标，可编辑或保留完整内容。" : "");
  }
  summaryText.addEventListener("input", updateSummary);
  updateSummary();
}

const contentSelection = document.getElementById("content-selection");
if (contentSelection) {
  const all = document.getElementById("content-select-all");
  const submit = contentSelection.querySelector("button");
  const boxes = Array.from(document.querySelectorAll('input[form="content-selection"]'));
  function updateSelection() {
    const count = boxes.filter(box => box.checked).length;
    all.checked = count > 0 && count === boxes.length;
    all.indeterminate = count > 0 && count < boxes.length;
    submit.disabled = count === 0;
    submit.textContent = count ? `删除勾选内容（${count}）` : "删除勾选内容";
  }
  function clearSelection() {
    for (const box of boxes) box.checked = false;
    updateSelection();
  }
  all.addEventListener("change", () => {
    for (const box of boxes) box.checked = all.checked;
    updateSelection();
  });
  for (const box of boxes) box.addEventListener("change", updateSelection);
  document.getElementById("content-filters").addEventListener("change", clearSelection);
  window.addEventListener("pageshow", clearSelection);
  updateSelection();
}
function openModal(id) {
  document.getElementById(id).classList.add("show");
  document.body.style.overflow = "hidden";
}
function closeModal(id) {
  document.getElementById(id).classList.remove("show");
  document.body.style.overflow = "";
}
document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    for (const modal of document.querySelectorAll(".modal.show")) closeModal(modal.id);
  }
});

// 只刷新生成中的只读草稿页，避免刷新重复提交表单。
if (document.querySelector("[data-compression-pending]")) {
  window.setTimeout(() => window.location.reload(), 2500);
}

async function refreshQuota(summary) {
  try {
    const response = await fetch(summary.dataset.quotaUrl);
    if (response.ok) summary.innerHTML = await response.text();
  } catch {
    // 请求失败时保留首屏的本地额度及来源。
  }
}
const quotaSummary = document.querySelector("[data-quota-url]");
if (quotaSummary) refreshQuota(quotaSummary);

// 选择来自当前渠道的候选项。提交时服务端再次核对当前配置和上游列表。
const llmConfirm = document.getElementById("llm-confirm");
if (llmConfirm) {
  const accept = llmConfirm.querySelector("[data-accept]");
  const cancel = llmConfirm.querySelector("[data-cancel]");
  cancel.onclick = () => llmConfirm.close();
  async function request(url, options) {
    const response = await fetch(url, options);
    if (response.status === 403) throw new Error("校验失败，请刷新页面后重试");
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "操作失败，请刷新页面");
    return data;
  }
  for (const form of document.querySelectorAll("form[data-llm]")) {
    const kind = form.dataset.llm;
    const status = form.closest(".llm-card").querySelector(".llm-message");
    const current = form.dataset.current;
    const label = form.dataset.label;
    const load = form.querySelector("[data-load-models]");
    if (load) {
      const models = form.querySelector("select");
      const save = form.querySelector("[type=submit]");
      models.onchange = () => { save.disabled = !models.value || models.value === current; };
      load.onclick = async () => {
        load.disabled = true;
        models.hidden = save.hidden = true;
        models.replaceChildren();
        status.textContent = "正在查询 " + label + " 的可用模型…";
        try {
          const data = await request(load.dataset.loadModels);
          for (const id of data.models) models.add(new Option(id, id));
          models.value = current;
          if (!models.value) models.add(new Option("请选择可用模型", "", true, true), 0);
          models.onchange();
          models.hidden = save.hidden = false;
          load.textContent = "刷新列表";
          status.textContent = "已获取 " + data.models.length + " 个模型";
        } catch (error) {
          status.textContent = error.message;
        } finally {
          load.disabled = false;
        }
      };
    }
    form.addEventListener("submit", event => {
      event.preventDefault();
      const payload = new URLSearchParams(new FormData(form));
      const reset = event.submitter && event.submitter.name === "reset";
      if (reset) payload.set("reset", "1");
      let prompt;
      if (kind === "provider") {
        prompt = "从 " + current + " 切换到 " + label + "？下一次模型调用将使用 " + label + " 的 Key 和额度。";
      } else if (kind === "model") {
        prompt = "将 " + label + " 的聊天模型从 " + current + " 切换为 " + payload.get("model") + "？下一次调用立即生效。";
      } else {
        prompt = "为 " + label + (reset ? " 恢复默认单价？" : " 保存固定单价？") + "已记录的花费不会改变。";
      }
      llmConfirm.querySelector("p").textContent = prompt;
      accept.textContent = kind === "prices" ? "确认修改" : "确认切换";
      accept.onclick = async () => {
        accept.disabled = cancel.disabled = true;
        payload.set("confirmed", "yes");
        try {
          await request(form.action, {method: "POST", body: payload, referrerPolicy: "strict-origin"});
          window.location.reload();
        } catch (error) {
          llmConfirm.close();
          status.textContent = error.message;
        } finally {
          accept.disabled = cancel.disabled = false;
        }
      };
      llmConfirm.showModal();
      cancel.focus();
    });
  }
}

const llmPlot = document.querySelector(".llm-plot");
if (llmPlot) {
  function highlight(event) {
    const bar = event.target.closest("[data-day]");
    if (!bar) return;
    const previous = llmPlot.querySelector(".selected");
    if (previous) previous.classList.remove("selected");
    bar.classList.add("selected");
    document.getElementById("llm-day").textContent = bar.dataset.day;
  }
  for (const type of ["pointerover", "focusin", "click"]) llmPlot.addEventListener(type, highlight);
  llmPlot.scrollLeft = llmPlot.scrollWidth;
}

const editor = document.getElementById("stk-editor");
if (editor) {
  const fields = editor.querySelector("form").elements;
  document.querySelector(".stk-grid").addEventListener("click", event => {
    const button = event.target.closest("button[data-edit]");
    if (!button) return;
    fields.old.value = button.dataset.file;
    fields.namedItem("name").value = button.dataset.name;
    fields.desc.value = button.dataset.desc;
    editor.showModal();
  });
  document.getElementById("stk-cancel").addEventListener("click", () => editor.close());

  const upload = document.getElementById("stk-add");
  const fileInput = document.getElementById("stk-file");
  const submit = upload.querySelector("button[type=submit]");
  const data = document.getElementById("stk-data");
  fileInput.addEventListener("change", () => {
    fileInput.setCustomValidity("");
    data.value = "";
    const file = fileInput.files[0];
    if (file && (file.size > 5 * 1024 * 1024 || file.size === 0)) {
      fileInput.setCustomValidity("请选择一张非空且不超过 5 MiB 的图片");
      fileInput.reportValidity();
    }
  });
  upload.addEventListener("submit", event => {
    event.preventDefault();
    if (submit.disabled) return;
    const file = fileInput.files[0];
    const reader = new FileReader();
    submit.disabled = true;
    reader.onload = () => {
      if (file === fileInput.files[0] && upload.reportValidity()) {
        data.value = reader.result;
        upload.submit();
      }
    };
    reader.onerror = () => {
      fileInput.setCustomValidity("文件读取失败，请重新选择图片");
      fileInput.reportValidity();
    };
    reader.onloadend = () => { submit.disabled = false; };
    reader.readAsDataURL(file);
  });
}

// 站点授权：官方登录页只以截图呈现在同源面板，点击和键盘输入经管理员鉴权后转发。
const authView = document.querySelector("[data-auth-view]");
if (authView) {
  const screen = document.getElementById("auth-screen");
  const statusLabel = authView.querySelector("[data-auth-status]");
  const errorLabel = authView.querySelector("[data-auth-error]");
  const remainingLabel = authView.querySelector("[data-auth-remaining]");
  const statusNames = {
    pending: "正在启动官方登录页",
    waiting_for_scan: "请扫码或按页面提示登录",
    waiting_for_user: "等待本人操作",
    manual_verification_required: "请本人完成安全验证",
    authorized: "授权成功",
    expired: "授权已超时",
    cancelled: "已取消",
    failed: "授权失败",
  };
  let actionPending = false;

  async function authAction(action, values = {}) {
    if (actionPending) {
      errorLabel.textContent = "上一个授权操作尚未完成，请稍候再试；本次输入未被发送";
      return false;
    }
    actionPending = true;
    try {
      const body = new URLSearchParams({ session: new URL(authView.dataset.statusUrl, window.location.href).searchParams.get("id"), action });
      for (const [key, value] of Object.entries(values)) body.set(key, String(value));
      const response = await fetch(authView.dataset.actionUrl, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
        body,
        credentials: "same-origin",
      });
      const result = await response.json();
      if (!response.ok || !result.ok) {
        errorLabel.textContent = result.error || "操作未执行，请刷新授权状态";
        return false;
      }
      errorLabel.textContent = "";
      return true;
    } catch {
      errorLabel.textContent = "面板连接失败，请先确认服务器状态，不要重复输入敏感信息";
      return false;
    } finally {
      actionPending = false;
    }
  }

  screen.addEventListener("click", event => {
    if (!screen.naturalWidth || !screen.naturalHeight) return;
    const rect = screen.getBoundingClientRect();
    const x = (event.clientX - rect.left) * screen.naturalWidth / rect.width;
    const y = (event.clientY - rect.top) * screen.naturalHeight / rect.height;
    authAction("click", { x: Math.round(x), y: Math.round(y) });
  });
  for (const button of authView.querySelectorAll("[data-auth-key]")) {
    button.addEventListener("click", () => authAction("key", { key: button.dataset.authKey }));
  }
  for (const button of authView.querySelectorAll("[data-auth-scroll]")) {
    button.addEventListener("click", () => authAction("scroll", { dx: 0, dy: button.dataset.authScroll === "up" ? -600 : 600 }));
  }
  const textForm = authView.querySelector("[data-auth-text]");
  textForm.addEventListener("submit", async event => {
    event.preventDefault();
    const input = textForm.elements.text;
    const text = input.value;
    if (!text) return;
    const accepted = await authAction("text", { text });
    if (accepted && input.value === text) input.value = "";
  });

  function renderRemaining(seconds) {
    if (!remainingLabel) return;
    const value = Number(seconds);
    if (!Number.isFinite(value)) return;
    const total = Math.max(0, Math.floor(value));
    const minutes = String(Math.floor(total / 60)).padStart(2, "0");
    const remainingSeconds = String(total % 60).padStart(2, "0");
    remainingLabel.textContent = `${minutes}:${remainingSeconds}`;
  }

  async function refreshAuth() {
    if (document.hidden) return;
    try {
      const response = await fetch(authView.dataset.statusUrl, { credentials: "same-origin", cache: "no-store" });
      const result = await response.json();
      if (!response.ok || !result.ok) return;
      statusLabel.textContent = statusNames[result.status] || result.status;
      errorLabel.textContent = result.error || "";
      // 倒计时仅展示服务端结果；过期与页面跳转仍由后端状态和 terminal 决定。
      renderRemaining(result.remaining_seconds);
      if (result.terminal) {
        window.location.href = authView.dataset.completeUrl;
        return;
      }
      screen.src = authView.dataset.screenUrl + "&_=" + Date.now();
    } catch {
      // 临时网络错误保留当前画面，避免自动重发任何表单或输入。
    }
  }
  window.setInterval(refreshAuth, 1600);
}

// 家庭与社交配置页：动态增删成员/群聊/屏蔽行，实时换算主动发送目标池占比。
const socialForm = document.querySelector("[data-social-form]");
if (socialForm) {
  let rowCounter = Date.now();
  const preview = document.getElementById("social-pool-preview");

  function updateSocialPool() {
    const blocked = new Set(Array.from(socialForm.querySelectorAll('[name="blocked_qq"]'), input => input.value.trim()));
    const entries = [];
    for (const row of socialForm.querySelectorAll('[data-social-row="member"]')) {
      const dm = row.querySelector("[data-pool-dm]");
      const pro = row.querySelector("[data-pool-pro]");
      const weight = Number(row.querySelector("[data-pool-weight]")?.value || 0);
      const label = (row.querySelector("[data-pool-label]")?.value || row.querySelector("[data-pool-qq]")?.value || "未命名家人").trim();
      const badge = row.querySelector("[data-pool-badge]");
      const qq = row.querySelector("[data-pool-qq]").value.trim();
      const enabled = Boolean(/^\d{5,12}$/.test(qq) && !blocked.has(qq) && dm?.checked && pro?.checked && weight > 0);
      entries.push({ scene: "private", label, weight: enabled ? weight : 0, badge, enabled });
    }
    for (const row of socialForm.querySelectorAll('[data-social-row="group"]')) {
      const mode = row.querySelector("[data-pool-mode]")?.value || "at_only";
      const pro = row.querySelector("[data-pool-pro]");
      const weight = Number(row.querySelector("[data-pool-weight]")?.value || 0);
      const rawName = (row.querySelector("[data-pool-label]")?.value || "").trim();
      const gid = (row.querySelector("[data-pool-qq]")?.value || "").trim();
      const label = rawName || (gid ? `群${gid}` : "未命名群聊");
      const badge = row.querySelector("[data-pool-badge]");
      const enabled = Boolean(socialForm.dataset.groupsEnabled === "1" && /^\d{5,12}$/.test(gid) &&
        mode !== "silent" && pro?.checked && weight > 0);
      entries.push({ scene: "group", label, weight: enabled ? weight : 0, badge, enabled });
    }
    const total = entries.reduce((acc, item) => acc + (item.enabled ? item.weight : 0), 0);
    for (const item of entries) {
      if (!item.badge) continue;
      if (!item.enabled || total <= 0) {
        item.badge.textContent = "未加入主动池";
      } else {
        item.badge.textContent = `主动占比 ${(item.weight * 100 / total).toFixed(1)}%`;
      }
    }
    if (preview) {
      preview.textContent = "";
      const active = entries.filter(item => item.enabled && total > 0);
      if (!active.length) {
        const empty = document.createElement("p");
        empty.className = "muted";
        empty.textContent = "当前没有启用任何主动搭话目标，请在下方勾选「加入主动私聊」或「允许群内主动说话」。";
        preview.appendChild(empty);
        return;
      }
      for (const item of active) {
        const box = document.createElement("div");
        box.className = "social-pool-item";
        const chip = document.createElement("span");
        chip.className = item.scene === "private" ? "chip chip-cyan" : "chip chip-violet";
        chip.textContent = item.scene === "private" ? "私聊" : "群聊";
        const name = document.createElement("b");
        name.textContent = item.label;
        const w = document.createElement("span");
        w.className = "muted";
        w.textContent = `权重 ${item.weight}`;
        const pct = document.createElement("span");
        pct.className = "social-pool-pct";
        pct.textContent = `${(item.weight * 100 / total).toFixed(1)}%`;
        box.append(chip, name, w, pct);
        preview.appendChild(box);
      }
    }
  }

  function addSocialRow(kind, prefillId = "") {
    const tpl = document.getElementById(`tpl-social-${kind}`);
    const list = document.getElementById(
      kind === "member" ? "social-members-list" : (kind === "group" ? "social-groups-list" : "social-blocked-list")
    );
    if (!tpl || !list) return;
    const key = `n${++rowCounter}`;
    const html = tpl.innerHTML.replaceAll("__IDX__", key);
    const wrap = document.createElement("div");
    wrap.innerHTML = html.trim();
    const node = wrap.firstElementChild;
    if (!node) return;
    if (prefillId && kind === "group") {
      const idInput = node.querySelector('input[name="group_id"]');
      if (idInput) idInput.value = prefillId;
    }
    list.appendChild(node);
    updateSocialPool();
  }

  socialForm.addEventListener("click", event => {
    const addBtn = event.target.closest("[data-social-add]");
    if (addBtn) {
      addSocialRow(addBtn.dataset.socialAdd);
      return;
    }
    const discBtn = event.target.closest("[data-discover-group]");
    if (discBtn) {
      addSocialRow("group", discBtn.dataset.discoverGroup);
      discBtn.remove();
      return;
    }
    const rmBtn = event.target.closest("[data-social-remove]");
    if (rmBtn) {
      const row = rmBtn.closest("[data-social-row]");
      if (row) {
        row.remove();
        updateSocialPool();
      }
    }
  });
  socialForm.addEventListener("input", updateSocialPool);
  socialForm.addEventListener("change", updateSocialPool);
  updateSocialPool();
}
