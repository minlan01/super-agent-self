/** G10: API slots + MoA + templates UI. */

import { sidecarRequest } from "../api";
import { showToast } from "../toast";
import { $ } from "../state";
import { escapeHtml } from "./util";
import { sendMessage } from "./send";

export function initCapabilitiesPanel() {
  // API slots: paste doc → generate
  $("#slot-generate")?.addEventListener("click", async () => {
    const textarea = $("#slot-doc") as HTMLTextAreaElement;
    const doc = textarea?.value?.trim();
    if (!doc || doc.length < 20) { showToast("请粘贴至少 20 字符的 API 文档", "error"); return; }
    try {
      showToast("LLM 解析中...", "info");
      const r = await sidecarRequest<{ data: { proposal: { name: string; base_url: string; description: string }; saved: unknown } }>(
        "POST", "/api/v1/system/api-slots/generate", { doc, save: true },
      );
      showToast(`已创建槽位「${r.data.proposal.name}」— 请在下方填入 API Key`, "success");
      void refreshSlotList();
    } catch (e) { showToast(`生成失败：${e}`, "error"); }
  });
  void refreshSlotList();
  void refreshTemplateList();
}

async function refreshSlotList() {
  const list = $("#slot-list");
  if (!list) return;
  try {
    const resp = await sidecarRequest<{ data: Array<{ name: string; base_url: string; description: string }> }>(
      "GET", "/api/v1/system/api-slots",
    );
    list.innerHTML = "";
    for (const slot of resp.data ?? []) {
      const row = document.createElement("div");
      row.style.cssText = "display:flex;gap:8px;align-items:center;padding:6px 0;font-size:13px;border-bottom:1px solid var(--border,#eee)";
      row.innerHTML = `<span style="flex:1"><strong>${escapeHtml(slot.name)}</strong><br><span style="font-size:11px;color:var(--muted,#888)">${escapeHtml(slot.description || slot.base_url)}</span></span>`;
      const del = document.createElement("button");
      del.textContent = "✕";
      del.style.cssText = "border:none;background:none;cursor:pointer;color:var(--muted,#999)";
      del.onclick = async () => {
        try {
          await sidecarRequest("DELETE", `/api/v1/system/api-slots/${slot.name}`);
          void refreshSlotList();
        } catch { /* */ }
      };
      row.append(del);
      list.append(row);
    }
  } catch { list.innerHTML = '<div style="font-size:12px;color:var(--muted,#888)">暂无槽位</div>'; }
}

async function refreshTemplateList() {
  const list = $("#template-list");
  if (!list) return;
  try {
    const resp = await sidecarRequest<{ data: Array<{ name: string; steps: Array<{ tool: string }>; run_count: number }> }>(
      "GET", "/api/v1/system/templates",
    );
    list.innerHTML = "";
    for (const tpl of resp.data ?? []) {
      const row = document.createElement("div");
      row.style.cssText = "display:flex;gap:8px;align-items:center;padding:6px 0;font-size:13px;border-bottom:1px solid var(--border,#eee)";
      row.innerHTML = `<span style="flex:1"><strong>${escapeHtml(tpl.name)}</strong> <span style="font-size:11px;color:var(--muted,#888)">(${tpl.steps.length}步·已用${tpl.run_count}次)</span></span>`;
      const run = document.createElement("button");
      run.textContent = "▶";
      run.style.cssText = "border:none;background:var(--accent,#4f6ef7);color:#fff;border-radius:6px;padding:2px 8px;cursor:pointer";
      run.onclick = () => {
        const vars = window.prompt("输入变量（如：日期=2026-09-01），留空直接运行：", "");
        const varMap: Record<string, string> = {};
        if (vars?.trim()) {
          for (const pair of vars.split(/[;；]/)) {
            const [k, v] = pair.split(/[=＝]/);
            if (k?.trim() && v?.trim()) varMap[k.trim()] = v.trim();
          }
        }
        const goal = `按模板「${tpl.name}」执行` + (Object.keys(varMap).length
          ? `，变量：${Object.entries(varMap).map(([k, v]) => `${k}=${v}`).join("；")}`
          : "");
        void sendMessage(goal);
      };
      const del = document.createElement("button");
      del.textContent = "✕";
      del.style.cssText = "border:none;background:none;cursor:pointer;color:var(--muted,#999)";
      del.onclick = async () => {
        try {
          await sidecarRequest("DELETE", `/api/v1/system/templates/${tpl.name}`);
          void refreshTemplateList();
        } catch { /* */ }
      };
      row.append(run, del);
      list.append(row);
    }
  } catch { list.innerHTML = '<div style="font-size:12px;color:var(--muted,#888)">暂无模板</div>'; }
}
