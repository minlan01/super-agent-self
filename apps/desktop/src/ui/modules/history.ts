/** Task history sidebar + historical task conversations + G7 conversation
 *  restore on login. */

import { sidecarRequest } from "../api";
import type { Task, TaskDetail } from "../types";
import { isTerminal } from "../types";
import { statusLabel } from "../labels";
import { state, taskHistory, $ } from "../state";
import { escapeHtml } from "./util";
import { addMessage } from "./messages";
import { renderToolCards } from "./toolcards";
import { showChatView } from "./views";
import { startTaskPolling, showDeliverySummary } from "./polling";

// ── G7: conversation history persistence ────────────────────────────
export async function loadRecentConversation(userId: string) {
  try {
    const resp = await sidecarRequest<{
      data: Array<{ id: string; title: string; messages: Array<{ role: string; content: string; created_at: string }> }>;
    }>("GET", `/api/v1/conversations?user_id=${userId}&limit=1`);
    const conv = resp.data?.[0];
    if (!conv || !conv.messages?.length) return;
    state.currentConversationId = conv.id;
    // restore up to 20 most recent messages into the chat area
    for (const msg of conv.messages.slice(-20)) {
      addMessage({
        id: `hist-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
        role: msg.role === "user" ? "user" : "agent",
        content: msg.content,
        timestamp: new Date(msg.created_at || Date.now()),
      });
    }
    showChatView();
    console.log(`[G7] restored conversation ${conv.id} (${conv.messages.length} messages)`);
  } catch (e) {
    console.debug("[G7] conversation restore failed:", e);
  }
}

// ── Task History ─────────────────────────────────────────────────

export async function loadTaskHistory() {
  try {
    const resp = await sidecarRequest<{ data: { items: Task[]; total: number } }>(
      "GET",
      "/api/v1/tasks?page=1&page_size=20",
    );
    const container = $("#task-history")!;
    const tasks = resp.data.items ?? [];
    taskHistory.length = 0;
    taskHistory.push(...tasks);

    if (!tasks.length) {
      container.innerHTML = `<div class="sidebar-empty">暂无任务</div>`;
      return;
    }

    container.innerHTML = "";
    for (const task of tasks.slice(0, 15)) {
      const item = document.createElement("div");
      item.className = "history-item";
      const title = task.goal.length > 25 ? task.goal.slice(0, 25) + "…" : task.goal;
      const time = formatRelativeTime(task.created_at ?? new Date().toISOString());
      item.innerHTML = `<span class="hi-title">${escapeHtml(title)}</span><span class="hi-time">${time}</span>`;
      item.addEventListener("click", () => {
        showChatView();
        state.activeTaskId = task.id;
        // Load this task's conversation into the chat view
        void loadTaskConversation(task);
      });
      container.append(item);
    }
  } catch {
    /* ignore */
  }
}

/** Load a historical task's full conversation into the chat view. */
export async function loadTaskConversation(task: Task) {
  const container = $("#chat-messages")!;
  container.innerHTML = "";

  // User goal bubble
  addMessage({
    id: `goal-${task.id}`,
    role: "user",
    content: task.goal,
    timestamp: new Date(task.created_at ?? new Date()),
  });

  // Fetch full detail (steps + results)
  let detail: TaskDetail | null = null;
  try {
    const resp = await sidecarRequest<{ data: TaskDetail }>(
      "GET",
      `/api/v1/tasks/${encodeURIComponent(task.id)}`,
    );
    detail = resp.data;
  } catch { /* fall back to task-only */ }

  // Agent status bubble with tool cards
  const statusInfo = statusLabel(task.status);
  let content = "";
  if (task.status === "completed") content = "任务完成 ✅";
  else if (task.status === "failed") content = `任务失败：${task.error ?? "未知错误"}`;
  else if (task.status === "awaiting_approval") content = "等待审批";
  else content = statusInfo.label;

  const agentMsg = addMessage({
    id: task.id,
    role: "agent",
    content,
    timestamp: new Date(task.created_at ?? new Date()),
    task,
    taskDetail: detail,
  });

  // Render tool cards
  if (detail?.steps?.length) {
    renderToolCards(agentMsg, detail.steps);
  }

  // Delivery summary for completed tasks
  if (task.status === "completed" && detail) {
    showDeliverySummary(agentMsg, detail);
  }

  // Resume polling if not terminal
  if (!isTerminal(task.status)) {
    startTaskPolling(task.id);
  }
}

function formatRelativeTime(iso: string): string {
  const d = new Date(iso);
  const diff = Date.now() - d.getTime();
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return "刚刚";
  if (mins < 60) return `${mins}分钟前`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}小时前`;
  return `${Math.floor(hours / 24)}天前`;
}
