/** Attachments (E11): dropped/selected text files ride along with the next
 *  message — content is prepended so the planner sees it in the goal. */

import { showToast } from "../toast";
import { $, state } from "../state";

const TEXT_FILE_EXTS = [
  ".txt", ".md", ".json", ".csv", ".log", ".xml", ".yml", ".yaml", ".ini",
  ".py", ".js", ".ts", ".html", ".css", ".sql", ".sh", ".ps1", ".bat",
  ".cfg", ".conf", ".toml", ".env",
];
const MAX_ATTACHMENTS = 3;
const MAX_ATTACHMENT_CHARS = 8000;

export function renderAttachmentChips() {
  const box = $("#attach-chips");
  if (!box) return;
  box.innerHTML = "";
  box.style.display = state.pendingAttachments.length ? "flex" : "none";
  state.pendingAttachments.forEach((a, idx) => {
    const chip = document.createElement("span");
    chip.textContent = `📎 ${a.name}`;
    chip.style.cssText =
      "font-size:12px;background:var(--bg-2,#eee);border-radius:10px;padding:2px 8px;cursor:pointer";
    chip.title = "点击移除";
    chip.addEventListener("click", () => {
      state.pendingAttachments.splice(idx, 1);
      renderAttachmentChips();
    });
    box.append(chip);
  });
}

export async function addAttachmentFiles(files: FileList | File[]) {
  for (const file of Array.from(files)) {
    if (state.pendingAttachments.length >= MAX_ATTACHMENTS) {
      showToast(`最多同时附上 ${MAX_ATTACHMENTS} 个文件`, "error");
      break;
    }
    const name = file.name.toLowerCase();
    const ext = name.slice(name.lastIndexOf("."));
    if (!TEXT_FILE_EXTS.includes(ext)) {
      showToast(`暂不支持该类型附件（${file.name}），支持文本/代码类文件`, "error");
      continue;
    }
    if (file.size > 512 * 1024) {
      showToast(`文件过大（>512KB）：${file.name}`, "error");
      continue;
    }
    const content = (await file.text()).slice(0, MAX_ATTACHMENT_CHARS);
    state.pendingAttachments.push({ name: file.name, content });
  }
  renderAttachmentChips();
}

export function initAttachments() {
  const input = document.createElement("input");
  input.type = "file";
  input.multiple = true;
  input.style.display = "none";
  document.body.append(input);
  input.addEventListener("change", () => {
    if (input.files?.length) void addAttachmentFiles(input.files);
    input.value = "";
  });
  $("#btn-attach")?.addEventListener("click", () => input.click());

  // drop zones: both views
  const zones = [$("#welcome-view"), $("#chat-view")];
  for (const zone of zones) {
    if (!zone) continue;
    zone.addEventListener("dragover", (e) => {
      e.preventDefault();
      zone.style.outline = "2px dashed var(--accent,#4f6ef7)";
      zone.style.outlineOffset = "-6px";
    });
    zone.addEventListener("dragleave", () => {
      zone.style.outline = "";
    });
    zone.addEventListener("drop", (e) => {
      e.preventDefault();
      zone.style.outline = "";
      const files = e.dataTransfer?.files;
      if (files?.length) void addAttachmentFiles(files);
    });
  }
}
