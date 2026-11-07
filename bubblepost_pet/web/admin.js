"use strict";

const themeIcons = document.querySelectorAll(".theme-icon");
function setTheme(light) {
  document.body.classList.toggle("light", light);
  for (const icon of themeIcons) icon.textContent = light ? "☾" : "☀";
}
function toggleTheme() {
  const light = !document.body.classList.contains("light");
  setTheme(light);
  localStorage.setItem("theme", light ? "light" : "dark");
}
setTheme(localStorage.getItem("theme") === "light");

function toggleAll(input) {
  for (const checkbox of document.querySelectorAll(".mem-cb")) checkbox.checked = input.checked;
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
