/** Gateway approval cards: pending list + inline approve/reject UI. */

import { sidecarRequest } from "../api";
import type { Approval } from "../types";
import { toolLabel } from "../labels";
import { showToast } from "../toast";
import { $, pendingApprovals, state } from "../state";
import { escapeHtml } from "./util";
import { showChatView } from "./views";
import { refreshBadges } from "./notifications";

/** Bell icon click — show pending approvals in chat view. */
export async function showPendingApprovals() {
  try {
    const resp = await sidecarRequest<{
      items: Approval[];
      total: number;
    }>("GET", "/api/v1/gateway-approvals?status=pending");

    if (!resp.items?.length) {
      showToast("没有待审批的请求", "info");
      return;
    }

    // Show chat view with approval cards
    showChatView();
    for (const approval of resp.items) {
      if (!pendingApprovals.find((a) => a.id === approval.id)) {
        pendingApprovals.push(approval);
      }
      renderApprovalCard(approval);
    }
  } catch (e) {
    showToast(`加载审批列表失败：${e}`, "error");
  }
}

export function renderApprovalCard(approval: Approval) {
  const card = document.createElement("div");
  card.className = "approval-card";
  const { icon, label } = toolLabel(approval.tool_name ?? "未知工具");

  card.innerHTML = `
    <div class="approval-card-header">
      <span>⚠️</span><span>需要你的批准</span>
    </div>
    <div class="approval-card-body">
      <div class="muted" style="font-size:13px;margin-bottom:8px">
        ${icon} <strong>${label}</strong> · 风险 ${approval.risk_level ?? "medium"}
      </div>
      ${approval.sanitized_args ? `<pre style="font-size:11px;background:var(--bg-2,#f5f5f5);border-radius:6px;padding:6px 8px;margin-bottom:8px;white-space:pre-wrap;max-height:120px;overflow-y:auto">${escapeHtml(JSON.stringify(approval.sanitized_args, null, 2))}</pre>` : ""}
      <div class="approval-actions">
        <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;margin-right:auto;cursor:pointer">
          <input type="checkbox" data-act="always" /> 以后总是允许
        </label>
        <button class="btn btn-primary btn-sm" data-act="approve">✅ 批准</button>
        <button class="btn btn-ghost btn-sm" data-act="reject">❌ 拒绝</button>
      </div>
    </div>`;

  card.querySelector('[data-act="approve"]')!.addEventListener("click", async () => {
    try {
      const always = (card.querySelector('[data-act="always"]') as HTMLInputElement)
        ?.checked;
      await sidecarRequest(
        "POST",
        `/api/v1/gateway-approvals/${encodeURIComponent(approval.id)}/vote`,
        { decision: "approve", reason: "桌面端批准" },
      );
      await sidecarRequest(
        "POST",
        `/api/v1/gateway-approvals/${encodeURIComponent(approval.id)}/resolve${
          always ? "?always_allow=true" : ""
        }`,
      );
      card.remove();
      showToast(always ? "已批准，该工具以后不再询问" : "已批准，任务继续", "success");
      void refreshBadges();
    } catch (e) {
      showToast(`审批失败：${e}`, "error");
    }
  });

  card.querySelector('[data-act="reject"]')!.addEventListener("click", async () => {
    try {
      await sidecarRequest(
        "POST",
        `/api/v1/gateway-approvals/${encodeURIComponent(approval.id)}/vote`,
        { decision: "reject", reason: "桌面端拒绝" },
      );
      await sidecarRequest(
        "POST",
        `/api/v1/gateway-approvals/${encodeURIComponent(approval.id)}/resolve`,
      );
      card.remove();
      showToast("已拒绝", "info");
    } catch (e) {
      showToast(`操作失败：${e}`, "error");
    }
  });

  // Append approval card: try to find the matching task's agent bubble,
  // fall back to any last agent bubble, fall back to chat container directly
  const messages = $("#chat-messages");
  if (!messages) return;

  const lastAgent =
    messages.querySelector<HTMLElement>(
      `.msg-row.agent[data-task-id="${state.activeTaskId}"] .msg-bubble`,
    ) ??
    messages.querySelector<HTMLElement>(
      ".msg-row.agent:last-of-type .msg-bubble",
    );

  if (lastAgent) {
    lastAgent.append(card);
  } else {
    // No agent message yet (e.g., approval from a background task) — append directly
    messages.append(card);
  }
  messages.scrollTop = messages.scrollHeight;
}
