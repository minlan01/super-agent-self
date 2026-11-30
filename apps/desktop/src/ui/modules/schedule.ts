/** G4: scheduled tasks sidebar. */

import { sidecarRequest } from "../api";
import { showToast } from "../toast";
import { $ } from "../state";

export async function loadScheduledList() {
  const list = $("#scheduled-list");
  if (!list) return;
  try {
    const resp = await sidecarRequest<{ data: Array<{ id: string; name: string; schedule: string; enabled: boolean; goal: string }> }>(
      "GET", "/api/v1/system/schedule",
    );
    const jobs = resp.data ?? [];
    list.innerHTML = "";
    if (!jobs.length) {
      list.innerHTML = '<div class="sidebar-empty">暂无定时任务</div>';
      return;
    }
    for (const job of jobs.slice(0, 10)) {
      const item = document.createElement("div");
      item.className = "sidebar-item";
      item.style.cssText = "display:flex;align-items:center;gap:6px;padding:4px 8px;font-size:12px;cursor:pointer;border-radius:6px";
      item.onmouseenter = () => (item.style.background = "var(--bg-2,#f5f5f5)");
      item.onmouseleave = () => (item.style.background = "");
      const label = document.createElement("span");
      label.style.flex = "1";
      label.style.overflow = "hidden";
      label.style.textOverflow = "ellipsis";
      label.style.whiteSpace = "nowrap";
      label.textContent = job.name || job.goal.slice(0, 20);
      label.title = `${job.goal} (${job.schedule})`;
      const del = document.createElement("span");
      del.textContent = "✕";
      del.title = "删除";
      del.style.cssText = "color:var(--muted,#999);cursor:pointer";
      del.onclick = async (e) => {
        e.stopPropagation();
        try {
          await sidecarRequest("DELETE", `/api/v1/system/schedule/${job.id}`);
          void loadScheduledList();
        } catch { /* */ }
      };
      item.append(label, del);
      list.append(item);
    }
  } catch { /* silent */ }
}

export function initSchedulePanel() {
  $("#btn-new-schedule")?.addEventListener("click", async () => {
    const goal = window.prompt("任务目标（如：每天早上 8 点给我发新闻摘要）：");
    if (!goal || !goal.trim()) return;
    const when = window.prompt("调度（every 1h / cron 表达式 / 2026-09-01T10:00 / on-exit:xxx.exe）：", "every 1h");
    if (!when || !when.trim()) return;
    try {
      await sidecarRequest("POST", "/api/v1/system/schedule", { name: goal.slice(0, 40), goal, when });
      showToast("定时任务已创建", "success");
      void loadScheduledList();
    } catch (e) { showToast(`创建失败：${e}`, "error"); }
  });
}
