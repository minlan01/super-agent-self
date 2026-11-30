/** Settings overlay cluster: API key/model, memory, sandbox, skills tabs. */

import { sidecarRequest } from "../api";
import { showToast } from "../toast";
import { $, $$, state } from "../state";
import { escapeHtml } from "./util";

export function initSettings() {
  const overlay = $("#settings-overlay")!;
  const keyInput = $("#setting-api-key") as HTMLInputElement;
  const modelSelect = $("#setting-default-model") as HTMLSelectElement;

  const saved = localStorage.getItem("ss-api-key") ?? "";
  keyInput.value = saved;
  const savedModel = localStorage.getItem("ss-model") ?? "deepseek";
  if (modelSelect) modelSelect.value = savedModel;

  // Tab switching
  $$(".settings-nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".settings-nav-item").forEach((b) => b.classList.remove("active"));
      $$(".settings-tab").forEach((t) => t.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      $(`.settings-tab[data-tab-content="${tab}"]`)?.classList.add("active");
      if (tab === "memory") void loadMemoryTab();
      if (tab === "sandbox") void loadSandboxTab();
      if (tab === "skills") void loadSkillsTab();
    });
  });

  $("#btn-settings")?.addEventListener("click", () => {
    overlay.classList.remove("hidden");
  });
  $("#settings-close")?.addEventListener("click", () => {
    overlay.classList.add("hidden");
  });
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) overlay.classList.add("hidden");
  });

  $("#settings-save")?.addEventListener("click", () => {
    localStorage.setItem("ss-api-key", keyInput.value.trim());
    if (modelSelect) localStorage.setItem("ss-model", modelSelect.value);
    overlay.classList.add("hidden");
    showToast("设置已保存（重启后生效）", "success");
  });

  // Memory save
  $("#memory-save")?.addEventListener("click", () => {
    void saveMemoryFiles();
  });

  // Bell = notification center only (U10: removed duplicate showPendingApprovals
  // binding — the notif panel in the boot section handles all notification display)
}

async function loadMemoryTab() {
  try {
    // Read memory files via file.read tool endpoint
    const layers = ["identity", "user", "memory"] as const;
    const ids = ["memory-identity", "memory-user", "memory-memory"] as const;
    for (let i = 0; i < layers.length; i++) {
      try {
        const resp = await sidecarRequest<{ content?: string }>(
          "GET",
          `/api/v1/memory/layer/${layers[i]}`,
        );
        const ta = $(`#${ids[i]}`) as HTMLTextAreaElement | null;
        if (ta) ta.value = resp.content ?? "";
      } catch {
        // Endpoint may not exist yet; leave placeholder
      }
    }
  } catch { /* ignore */ }
}

async function saveMemoryFiles() {
  const layers = ["identity", "user", "memory"] as const;
  const ids = ["memory-identity", "memory-user", "memory-memory"] as const;
  let saved = 0;
  for (let i = 0; i < layers.length; i++) {
    const ta = $(`#${ids[i]}`) as HTMLTextAreaElement | null;
    if (!ta) continue;
    try {
      await sidecarRequest("POST", `/api/v1/memory/layer/${layers[i]}`, {
        content: ta.value,
      });
      saved++;
    } catch {
      // try next
    }
  }
  showToast(saved > 0 ? `已保存 ${saved} 个记忆文件` : "保存失败（端点不可用）", saved > 0 ? "success" : "error");
}

// ── Sandbox tab ──────────────────────────────────────────────

async function loadSandboxTab() {
  try {
    const status = await sidecarRequest<{
      whitelist: string[];
      suggested: Array<{ name: string; path: string; allowed: boolean }>;
    }>("GET", "/api/v1/system/sandbox");

    state.sandboxAllowedPaths = [...status.whitelist];

    // Render suggested dirs as checkboxes
    const container = $("#sandbox-suggested");
    if (container) {
      container.innerHTML = "";
      for (const dir of status.suggested ?? []) {
        const label = document.createElement("label");
        label.style.cssText = "display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = dir.allowed;
        cb.dataset.path = dir.path;
        cb.addEventListener("change", () => {
          if (cb.checked && !state.sandboxAllowedPaths.includes(dir.path)) {
            state.sandboxAllowedPaths.push(dir.path);
          } else if (!cb.checked) {
            state.sandboxAllowedPaths = state.sandboxAllowedPaths.filter((p) => p !== dir.path);
          }
        });
        label.append(cb);
        label.append(document.createTextNode(`📁 ${dir.name} (${dir.path})`));
        container.append(label);
      }
    }

    // Show current whitelist
    const current = $("#sandbox-current");
    if (current) {
      current.innerHTML =
        status.whitelist.length > 0
          ? status.whitelist.map((p) => `✅ ${escapeHtml(p)}`).join("<br>")
          : "（白名单为空，仅允许工作区写入）";
    }

    // Add custom path button
    $("#sandbox-add")?.addEventListener("click", () => {
      const input = $("#sandbox-custom-path") as HTMLInputElement;
      if (input?.value.trim()) {
        state.sandboxAllowedPaths.push(input.value.trim());
        input.value = "";
        if (current) {
          current.innerHTML = state.sandboxAllowedPaths.map((p) => `✅ ${p}`).join("<br>");
        }
      }
    });

    // Save button
    $("#sandbox-save")?.addEventListener("click", async () => {
      try {
        const result = await sidecarRequest<{ saved: string[]; rejected: string[] }>(
          "POST",
          "/api/v1/system/sandbox",
          { paths: state.sandboxAllowedPaths },
        );
        showToast(
          `已保存 ${result.saved.length} 条白名单` +
            (result.rejected.length > 0 ? `，${result.rejected.length} 条被拒绝` : ""),
          "success",
        );
        void loadSandboxTab(); // reload
      } catch (e) {
        showToast(`保存失败：${e}`, "error");
      }
    });
  } catch {
    showToast("沙箱端点不可用", "error");
  }
}

// ── Skills tab ───────────────────────────────────────────────

async function loadSkillsTab() {
  try {
    const resp = await sidecarRequest<{
      skills: Array<{ name: string; description: string; category: string }>;
    }>("GET", "/api/v1/system/skills");

    const container = $("#skills-list");
    if (container) {
      container.innerHTML = "";
      for (const skill of resp.skills ?? []) {
        const item = document.createElement("div");
        item.className = "model-info";
        item.innerHTML = `
          <div style="font-weight:500">🎯 ${escapeHtml(skill.name)}</div>
          <div style="font-size:12px">${escapeHtml(skill.description)}</div>
          <div style="font-size:11px;color:var(--text-tertiary)">分类: ${escapeHtml(skill.category)}</div>
        `;
        container.append(item);
      }
      if (!resp.skills?.length) {
        container.innerHTML = `<div class="muted">暂无技能。Agent 会自动学习常用工作流。</div>`;
      }
    }
  } catch {
    /* endpoint may not exist yet */
  }
}
