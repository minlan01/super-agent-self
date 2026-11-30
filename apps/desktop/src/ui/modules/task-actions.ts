/** Task operations: rollout replay (F2-7), stop/retry/fork/review buttons
 *  (G1), and the global E-Stop in the header. */

import { sidecarRequest } from "../api";
import { showToast } from "../toast";
import { $ } from "../state";
import { addMessage } from "./messages";
import { startTaskPolling } from "./polling";

// ── Rollout replay (F2-7): fetch a task's rollout archive and render
// an event timeline card in the chat.
async function showRolloutReplay(taskId: string) {
  try {
    const resp = await sidecarRequest<{ data: Array<{ ts: string; event: string; data: Record<string, unknown> }> }>(
      "GET",
      `/api/v1/system/rollouts/${encodeURIComponent(taskId)}`,
    );
    const events = resp.data ?? [];
    const el = addMessage({
      id: `replay-${Date.now()}`, role: "agent", content: "", timestamp: new Date(),
    });
    const body = el.querySelector<HTMLElement>(".msg-body");
    if (!body) return;
    body.innerHTML = "";
    const box = document.createElement("div");
    box.style.cssText = "border:1px solid var(--border,#ddd);border-radius:12px;padding:10px 12px;max-width:420px;font-size:12px";
    const title = document.createElement("div");
    title.textContent = `🎬 任务回放（${events.length} 个事件）`;
    title.style.cssText = "font-weight:600;margin-bottom:6px";
    box.append(title);
    for (const ev of events.slice(-30)) {
      const row = document.createElement("div");
      row.style.cssText = "display:flex;gap:8px;padding:2px 0;color:var(--muted,#666)";
      const icon = ev.event === "task_started" ? "🚀" :
        ev.event === "step" ? "·" :
        ev.event === "task_finished" ? "✅" :
        ev.event === "task_failed" ? "❌" : "·";
      const tool = (ev.data as { tool?: string }).tool ?? "";
      const status = (ev.data as { status?: string }).status ?? "";
      row.textContent = `${icon} ${ev.ts?.slice(11, 19) || ""} ${ev.event}${tool ? ` · ${tool}` : ""}${status ? ` (${status})` : ""}`;
      box.append(row);
    }
    body.append(box);
  } catch (e) {
    showToast(`回放加载失败：${e}`, "error");
  }
}

export function addReplayButton(row: HTMLElement, taskId: string) {
  const header = row.querySelector(".msg-header");
  if (!header || header.querySelector(".replay-btn")) return;
  const btn = document.createElement("button");
  btn.textContent = "🎬";
  btn.title = "查看任务回放";
  btn.className = "replay-btn";
  btn.style.cssText = "border:none;background:none;cursor:pointer;font-size:13px";
  btn.addEventListener("click", () => void showRolloutReplay(taskId));
  header.append(btn);
}

// ── G1: task stop + retry + fork + review buttons ───────────────────
export function addTaskActionButtons(row: HTMLElement, taskId: string, status: string) {
  const header = row.querySelector(".msg-header");
  if (!header || header.querySelector(".task-stop-btn")) return;

  if (status === "executing" || status === "pending" || status === "awaiting_approval") {
    const stop = document.createElement("button");
    stop.textContent = "⏹";
    stop.title = "停止此任务";
    stop.className = "task-stop-btn";
    stop.style.cssText = "border:none;background:none;cursor:pointer;font-size:13px;color:#e53e3e";
    stop.addEventListener("click", async () => {
      try {
        await sidecarRequest("POST", `/api/v1/tasks/${encodeURIComponent(taskId)}/cancel`);
        showToast("已发送停止请求", "info");
      } catch (e) { showToast(`停止失败：${e}`, "error"); }
    });
    header.append(stop);
  }

  if (status === "failed" || status === "completed") {
    const retry = document.createElement("button");
    retry.textContent = "🔄";
    retry.title = "重试此任务";
    retry.style.cssText = "border:none;background:none;cursor:pointer;font-size:13px";
    retry.addEventListener("click", async () => {
      try {
        await sidecarRequest("POST", `/api/v1/tasks/${encodeURIComponent(taskId)}/retry`);
        showToast("任务已重新排队", "success");
        startTaskPolling(taskId);
      } catch (e) { showToast(`重试失败：${e}`, "error"); }
    });
    header.append(retry);

    const fork = document.createElement("button");
    fork.textContent = "🌿";
    fork.title = "分叉：只做剩余部分";
    fork.style.cssText = "border:none;background:none;cursor:pointer;font-size:13px";
    fork.addEventListener("click", async () => {
      try {
        const r = await sidecarRequest<{ data: { task_id: string; remaining_tools: string[] } }>(
          "POST", `/api/v1/tasks/${encodeURIComponent(taskId)}/fork`,
        );
        showToast(`已分叉（剩余 ${r.data.remaining_tools.length} 步），正在执行`, "success");
        await sidecarRequest("POST", `/api/v1/tasks/${encodeURIComponent(r.data.task_id)}/execute`);
        addMessage({ id: r.data.task_id, role: "agent", content: "分叉任务已启动...", timestamp: new Date() });
        startTaskPolling(r.data.task_id);
      } catch (e) { showToast(`分叉失败：${e}`, "error"); }
    });
    header.append(fork);

    const review = document.createElement("button");
    review.textContent = "🔍";
    review.title = "查看 AI 审查报告";
    review.style.cssText = "border:none;background:none;cursor:pointer;font-size:13px";
    review.addEventListener("click", async () => {
      try {
        const r = await sidecarRequest<{ data: { steps: number; completed: number; failed: number; findings: string[]; review: string } }>(
          "GET", `/api/v1/system/review/${encodeURIComponent(taskId)}`,
        );
        const d = r.data;
        const lines = [
          `🔍 AI 审查报告：${d.review === "ok" ? "✅ 正常" : "⚠️ 需要关注"}`,
          `步骤：${d.steps}（完成 ${d.completed} / 失败 ${d.failed}）`,
          ...(d.findings.length ? d.findings.map((f) => `· ${f}`) : ["· 无异常发现"]),
        ];
        addMessage({ id: `review-${Date.now()}`, role: "agent", content: lines.join("\n"), timestamp: new Date() });
      } catch { showToast("暂无审查报告", "info"); }
    });
    header.append(review);
  }
}

// ── G1: global E-Stop in the header ────────────────────────────────
export async function toggleEstop() {
  try {
    const st = await sidecarRequest<{ data: { active: boolean } }>("GET", "/api/v1/system/estop");
    const next = !st.data.active;
    await sidecarRequest("POST", "/api/v1/system/estop", { action: next ? "on" : "off", reason: "UI" });
    const btn = $("#estop-btn");
    if (btn) {
      btn.textContent = next ? "🛑" : "🚨";
      btn.title = next ? "急停已激活（点击解除）" : "紧急停止所有任务";
      btn.style.color = next ? "#e53e3e" : "";
    }
    showToast(next ? "🛑 急停已激活：所有任务暂停" : "✅ 急停已解除", next ? "error" : "success");
  } catch (e) { showToast(`急停操作失败：${e}`, "error"); }
}
