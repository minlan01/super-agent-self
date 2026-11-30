/** G9: notification center (bell dropdown) + pending-approval badges. */

import { sidecarRequest } from "../api";
import type { Approval } from "../types";
import { $, pendingApprovals, state } from "../state";
import { renderApprovalCard } from "./approvals";

export async function toggleNotificationPanel() {
  const existing = $("#notif-panel");
  if (existing) { existing.remove(); return; }

  const panel = document.createElement("div");
  panel.id = "notif-panel";
  panel.style.cssText =
    "position:fixed;right:16px;top:60px;width:340px;max-height:400px;overflow-y:auto;" +
    "background:var(--bg-1,#fff);border:1px solid var(--border,#ddd);border-radius:12px;" +
    "box-shadow:0 8px 32px rgba(0,0,0,.18);z-index:1000;padding:12px";

  const title = document.createElement("div");
  title.textContent = "🔔 通知中心";
  title.style.cssText = "font-weight:600;margin-bottom:8px;display:flex;justify-content:space-between;align-items:center";
  const clearBtn = document.createElement("button");
  clearBtn.textContent = "全部已读";
  clearBtn.style.cssText = "font-size:12px;border:none;background:none;color:var(--accent,#4f6ef7);cursor:pointer";
  clearBtn.onclick = async () => {
    try {
      await sidecarRequest("POST", "/api/v1/notifications/mark-all-read");
      void refreshNotifPanel(panel);
    } catch { /* */ }
  };
  title.append(clearBtn);
  panel.append(title);

  const list = document.createElement("div");
  list.id = "notif-list";
  panel.append(list);
  document.body.append(panel);
  void refreshNotifPanel(panel);

  setTimeout(() => {
    const closer = (ev: MouseEvent) => {
      if (!panel.contains(ev.target as Node)) {
        panel.remove();
        document.removeEventListener("click", closer);
      }
    };
    document.addEventListener("click", closer);
  }, 0);
}

async function refreshNotifPanel(panel: HTMLElement) {
  const list = panel.querySelector("#notif-list");
  if (!list) return;
  list.innerHTML = '<div style="color:var(--muted,#999);text-align:center;padding:12px">加载中...</div>';
  try {
    const resp = await sidecarRequest<{
      data: Array<{ id: string; title: string; message: string; ntype: string; read: boolean; created_at: string }>;
    }>("GET", "/api/v1/notifications?limit=20");
    const items = resp.data ?? [];
    list.innerHTML = "";
    if (!items.length) {
      list.innerHTML = '<div style="color:var(--muted,#999);text-align:center;padding:12px">暂无通知</div>';
      return;
    }
    for (const n of items) {
      const item = document.createElement("div");
      item.style.cssText = `padding:8px;border-bottom:1px solid var(--border,#eee);font-size:13px;${n.read ? "opacity:.55" : ""}`;
      const title = document.createElement("div");
      title.style.fontWeight = n.read ? "400" : "600";
      title.textContent = `${n.ntype === "warning" ? "⚠️" : "ℹ️"} ${n.title}`;
      const body = document.createElement("div");
      body.style.cssText = "color:var(--muted,#666);font-size:12px;margin-top:2px;white-space:pre-wrap";
      body.textContent = n.message?.slice(0, 200) ?? "";
      const time = document.createElement("div");
      time.style.cssText = "font-size:11px;color:var(--muted,#999);margin-top:2px";
      time.textContent = n.created_at?.slice(0, 16).replace("T", " ") ?? "";
      item.append(title, body, time);
      if (!n.read) {
        item.onclick = async () => {
          try {
            await sidecarRequest("POST", `/api/v1/notifications/${n.id}/read`);
            item.style.opacity = ".55";
          } catch { /* */ }
        };
      }
      list.append(item);
    }
  } catch {
    list.innerHTML = '<div style="color:var(--muted,#999);text-align:center;padding:12px">加载失败</div>';
  }
}

// ── Badges ───────────────────────────────────────────────────────

export async function refreshBadges() {
  if (state.badgeTimer) return; // debounce
  state.badgeTimer = window.setTimeout(() => (state.badgeTimer = null), 5000);

  try {
    const resp = await sidecarRequest<{
      items: Approval[];
      total: number;
    }>("GET", "/api/v1/gateway-approvals?status=pending");

    const badge = $("#notif-badge");
    if (badge) badge.textContent = resp.total > 0 ? String(resp.total) : "";

    for (const approval of resp.items ?? []) {
      if (!pendingApprovals.find((a) => a.id === approval.id)) {
        pendingApprovals.push(approval);
        renderApprovalCard(approval);
      }
    }
  } catch {
    /* ignore */
  }
}
