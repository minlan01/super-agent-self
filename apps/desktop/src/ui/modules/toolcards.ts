/** Tool step cards rendered inside agent bubbles (expandable args/result). */

import type { TaskDetail } from "../types";
import { toolLabel, statusLabel } from "../labels";
import { showToast } from "../toast";
import { escapeHtml } from "./util";

export function renderToolCards(container: HTMLElement, steps: TaskDetail["steps"]) {
  for (const step of steps) {
    const { icon, label } = toolLabel(step.tool_name);
    const card = document.createElement("div");
    card.className = "tool-card";

    const status = statusLabel(step.status);
    const statusClass =
      step.status === "completed"
        ? "ok"
        : step.status === "failed"
          ? "error"
          : "running";

    const args = step.args ? JSON.stringify(step.args, null, 2) : "（无参数）";
    const result = step.error ?? step.result ?? "（无结果）";

    // Extract file path from args or result for "open location" button
    let filePath: string | null = null;
    try {
      const parsed = step.args;
      if (parsed && typeof parsed === "object") {
        // Common path fields
        const pathFields = ["path", "source_path", "dest_dir", "file_path", "target"];
        for (const field of pathFields) {
          if (parsed[field]) {
            filePath = String(parsed[field]);
            break;
          }
        }
      }
      if (!filePath && step.result) {
        // Try to extract path from result string
        const pathMatch = step.result.match(/(?:写入|导出到|exported to|saved to)[:\s]+(.+)/i);
        if (pathMatch) filePath = pathMatch[1].trim();
      }
    } catch { /* ignore */ }

    card.innerHTML = `
      <div class="tool-card-header" data-expand>
        <span class="tool-icon">${icon}</span>
        <span class="tool-name">${label}</span>
        <span class="tool-status ${statusClass}">${status.icon} ${status.label}</span>
        <span class="expand-arrow">▶</span>
      </div>
      <div class="tool-card-body">
        <pre>${escapeHtml(args)}</pre>
        <div class="muted" style="font-size:11px;margin-top:4px">结果：</div>
        <pre>${escapeHtml(result)}</pre>
        ${filePath && step.status === "completed" ? `
          <div style="margin-top:8px;display:flex;gap:8px">
            <button class="btn btn-ghost btn-sm" data-open-path="${escapeHtml(filePath)}">📁 打开位置</button>
            <button class="btn btn-ghost btn-sm" data-copy-path="${escapeHtml(filePath)}">📋 复制路径</button>
          </div>
        ` : ""}
      </div>`;

    card
      .querySelector("[data-expand]")!
      .addEventListener("click", () => card.classList.toggle("expanded"));

    // Open location button
    const openBtn = card.querySelector<HTMLButtonElement>("[data-open-path]");
    openBtn?.addEventListener("click", async (e) => {
      e.stopPropagation();
      const path = openBtn.dataset.openPath ?? "";
      try {
        const { revealItemInDir, openPath } = await import("@tauri-apps/plugin-opener");
        try {
          await revealItemInDir(path);
        } catch {
          const dir = path.replace(/[^\\\/]+$/, "");
          await openPath(dir || path);
        }
      } catch {
        showToast(`无法打开：${path}`, "error");
      }
    });

    // Copy path button
    const copyBtn = card.querySelector<HTMLButtonElement>("[data-copy-path]");
    copyBtn?.addEventListener("click", (e) => {
      e.stopPropagation();
      const path = copyBtn.dataset.copyPath ?? "";
      navigator.clipboard.writeText(path).then(() => {
        showToast("路径已复制", "success", 1500);
      });
    });

    container.querySelector(".msg-bubble")?.append(card);
  }
}
