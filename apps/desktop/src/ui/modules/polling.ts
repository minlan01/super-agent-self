/** Task polling (2s interval) + delivery summary for finished tasks. */

import { sidecarRequest } from "../api";
import type { TaskDetail } from "../types";
import { isTerminal } from "../types";
import { statusLabel } from "../labels";
import { showToast } from "../toast";
import { state } from "../state";
import { renderToolCards } from "./toolcards";
import { addReplayButton, addTaskActionButtons } from "./task-actions";
import { speakText } from "./speak";
import { escapeHtml } from "./util";

export function startTaskPolling(taskId: string) {
  let errorCount = 0;
  const interval = setInterval(async () => {
    try {
      const resp = await sidecarRequest<{ data: TaskDetail }>(
        "GET",
        `/api/v1/tasks/${encodeURIComponent(taskId)}`,
      );
      const task = resp.data;
      errorCount = 0; // Reset on success

      // Find the agent message for this task
      const existing = document.querySelector<HTMLElement>(
        `.msg-row.agent[data-task-id="${taskId}"]`,
      );

      if (existing) {
        // Update status text
        const s = statusLabel(task.status);
        let content = "";
        if (task.status === "executing") content = "正在执行...";
        else if (task.status === "awaiting_approval") content = "⏳ 等待你的审批（点上方铃铛查看）";
        else if (task.status === "completed") content = "✅ 任务完成";
        else if (task.status === "failed")
          content = `❌ 任务失败：${task.error ?? "未知错误"}`;
        else content = s.label;

        const bodyEl = existing.querySelector<HTMLElement>(".msg-body");
        if (bodyEl) bodyEl.textContent = content;

        // Update status tag
        existing.querySelector(".msg-header .status-tag")?.remove();
        const tag = document.createElement("span");
        tag.className = `status-tag ${task.status}`;
        tag.textContent = `${s.icon} ${s.label}`;
        existing.querySelector(".msg-header")?.append(tag);

        // Render tool cards — U7: diff update, not delete-all/recreate
        // (previously every 2s poll wiped expanded cards, forcing them closed)
        if (task.steps?.length) {
          const existingCards = existing.querySelectorAll(".tool-card");
          if (existingCards.length !== task.steps.length) {
            // count changed — full re-render (new/removed steps)
            existing.querySelectorAll(".tool-card").forEach((c) => c.remove());
            renderToolCards(existing, task.steps);
          } else {
            // same count — update status + result in-place (N2 fix: also
            // refresh result <pre> when status flips, not just the label)
            existingCards.forEach((card, i) => {
              const step = task.steps?.[i];
              if (!step) return;
              const statusEl = card.querySelector<HTMLElement>(".tool-status");
              if (statusEl) {
                const s = statusLabel(step.status);
                statusEl.textContent = `${s.icon} ${s.label}`;
                statusEl.className = `tool-status ${step.status}`;
              }
              // N2: update result pre if status is terminal and result exists
              if (step.result && (step.status === "completed" || step.status === "failed")) {
                const resultEl = card.querySelectorAll("pre")[0];
                if (resultEl && resultEl.textContent !== step.result) {
                  resultEl.textContent = step.result;
                }
              }
            });
          }
        }
      }

      // Stop polling when terminal
      if (isTerminal(task.status)) {
        clearInterval(interval);
        state.taskRunning = false;
        if (existing) {
          addReplayButton(existing, taskId);
          addTaskActionButtons(existing, taskId, task.status);
        } // F2-7 replay button
        if (task.status === "completed") {
          showToast("任务完成", "success");
          showDeliverySummary(existing ?? null, task);
          // F3-2: auto-speak the delivery summary when enabled
          if (state.autoSpeak) {
            const files = (task.steps ?? [])
              .filter((s) => s.status === "completed" && s.result)
              .map((s) => s.result)
              .slice(0, 3)
              .join("；");
            void speakText(`任务完成。${files ? `产出：${files}` : ""}`.slice(0, 300),
              document.body);
          }
        } else if (task.status === "failed") {
          showToast("任务失败", "error");
        }
      }
    } catch (err) {
      errorCount++;
      console.warn(`[poll] Task ${taskId} error #${errorCount}:`, err);
      // Only stop after 5 consecutive errors (network glitch tolerance)
      if (errorCount >= 5) {
        clearInterval(interval);
        console.error("[poll] Stopped after 5 consecutive errors");
        // U6: update the message bubble so the user knows what happened
        const staleEl = document.querySelector<HTMLElement>(
          `.msg-row.agent[data-task-id="${taskId}"] .msg-body`,
        );
        if (staleEl) {
          staleEl.innerHTML =
            '<span style="color:var(--muted,#999)">📡 连接中断，无法获取任务状态。</span>' +
            '<br><span style="font-size:12px;color:var(--muted,#888)">请检查网络或刷新页面后重试。</span>';
        }
        showToast("连接中断：任务状态获取失败，请检查网络", "error");
      }
    }
  }, 2000);
}

export function showDeliverySummary(msgRow: HTMLElement | null, task: TaskDetail) {
  if (!msgRow) return;

  // Collect output files from completed steps
  const files: Array<{ name: string; path: string; size?: number }> = [];
  for (const step of task.steps ?? []) {
    if (step.status !== "completed") continue;
    const isFileTool = step.tool_name?.startsWith("file.") || step.tool_name === "shell.execute";
    if (!isFileTool) continue;

    try {
      const parsed = step.args;
      if (parsed && typeof parsed === "object") {
        const pathFields = ["path", "source_path", "dest_dir", "file_path", "target"];
        for (const field of pathFields) {
          if (parsed[field]) {
            const p = String(parsed[field]);
            files.push({
              name: p.split(/[\\\/]/).pop() ?? p,
              path: p,
            });
            break;
          }
        }
      }
    } catch { /* ignore */ }
  }

  if (!files.length) return;

  const bubble = msgRow.querySelector(".msg-bubble");
  if (!bubble) return;

  const delivery = document.createElement("div");
  delivery.className = "delivery-summary";
  delivery.innerHTML = `
    <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;font-size:13px;font-weight:500;color:var(--success)">
      📦 交付文件（${files.length}）
    </div>
    ${files.map(f => `
      <div style="display:flex;align-items:center;gap:8px;padding:6px 8px;background:var(--bg-input);border-radius:6px;margin-bottom:4px;font-size:12px">
        <span>📄</span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(f.name)}</span>
        <button class="btn btn-ghost btn-sm" data-open="${escapeHtml(f.path)}" style="padding:2px 8px;font-size:11px">📁</button>
      </div>
    `).join("")}`;

  delivery.querySelectorAll<HTMLButtonElement>("[data-open]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const path = btn.dataset.open ?? "";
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
  });

  bubble.append(delivery);
}
