/** Search (Ctrl+K): overlay searching local task history + backend index. */

import { sidecarRequest } from "../api";
import type { Task } from "../types";
import { $, state, taskHistory } from "../state";
import { escapeHtml } from "./util";
import { showChatView } from "./views";
import { startTaskPolling } from "./polling";
import { loadTaskConversation } from "./history";

export function initSearch() {
  const overlay = $("#search-overlay")!;
  const input = $("#search-input") as HTMLInputElement;
  const results = $("#search-results")!;

  function open() {
    overlay.classList.remove("hidden");
    input.value = "";
    input.focus();
    renderResults("");
  }
  function close() {
    overlay.classList.add("hidden");
  }

  async function renderResults(query: string) {
    const q = query.toLowerCase();

    // Local search from sidebar tasks
    const localFiltered = taskHistory.filter(
      (t) => !q || t.goal.toLowerCase().includes(q),
    );

    results.innerHTML = "";

    // Show local results first
    if (localFiltered.length) {
      const header = document.createElement("div");
      header.className = "search-result-item muted";
      header.style.cssText = "font-size:11px;padding:4px 12px;";
      header.textContent = "📋 最近任务";
      results.append(header);
    }

    for (const task of localFiltered.slice(0, 8)) {
      const item = document.createElement("div");
      item.className = "search-result-item";
      item.innerHTML = `<span>📋</span><span>${escapeHtml(task.goal.slice(0, 50))}</span>`;
      item.addEventListener("click", () => {
        close();
        showChatView();
        state.activeTaskId = task.id;
        startTaskPolling(task.id);
      });
      results.append(item);
    }

    // Backend search for more results (if query is long enough)
    if (q.length >= 2 && state.currentUser) {
      try {
        const resp = await sidecarRequest<{
          tasks: Array<{ id: string; goal: string; status: string }>;
          total: number;
        }>("GET", `/api/v1/search?q=${encodeURIComponent(q)}`);

        const remoteIds = new Set(localFiltered.map((t) => t.id));
        const remote = (resp.tasks ?? []).filter((t) => !remoteIds.has(t.id));

        if (remote.length) {
          const header = document.createElement("div");
          header.className = "search-result-item muted";
          header.style.cssText = "font-size:11px;padding:4px 12px;";
          header.textContent = `🔍 全部结果（${resp.total}）`;
          results.append(header);

          for (const task of remote.slice(0, 7)) {
            const item = document.createElement("div");
            item.className = "search-result-item";
            item.innerHTML = `<span>📋</span><span>${escapeHtml(task.goal.slice(0, 50))}</span>`;
            item.addEventListener("click", () => {
              close();
              showChatView();
              state.activeTaskId = task.id;
              // U11: load the full task conversation (not just polling)
              void loadTaskConversation(task as Task);
            });
            results.append(item);
          }
        }
      } catch {
        // Backend search unavailable, local results only
      }
    }

    if (!results.children.length) {
      results.innerHTML = `<div class="search-result-item muted">未找到结果</div>`;
    }
  }

  $("#sidebar-search")?.addEventListener("click", open);
  $("#btn-search-toggle")?.addEventListener("click", open);

  input.addEventListener("input", () => renderResults(input.value));
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape") close();
  });
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) close();
  });
}
