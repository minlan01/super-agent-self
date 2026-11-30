/** G5: Telegram settings panel. */

import { sidecarRequest } from "../api";
import { showToast } from "../toast";
import { $ } from "../state";

async function refreshTelegramStatus() {
  const el = $("#tg-status");
  if (!el) return;
  try {
    const st = await sidecarRequest<{ data: { running: boolean; configured: boolean; paired: boolean } }>(
      "GET", "/api/v1/system/telegram",
    );
    const d = st.data;
    el.innerHTML =
      `${d.running ? "🟢 运行中" : d.configured ? "🟡 已配置未运行" : "⚪ 未配置"}` +
      ` ${d.paired ? "· 已配对 ✅" : "· 未配对"}`;
  } catch { el.textContent = "状态获取失败"; }
}

export function initTelegramPanel() {
  $("#tg-save")?.addEventListener("click", async () => {
    const input = $("#tg-token") as HTMLInputElement;
    const token = input?.value?.trim();
    if (!token) { showToast("请先粘贴 Bot Token", "error"); return; }
    try {
      await sidecarRequest("POST", "/api/v1/system/telegram", { bot_token: token });
      showToast("Token 已保存，频道启动中...", "success");
      input.value = "";
      void refreshTelegramStatus();
    } catch (e) { showToast(`保存失败：${e}`, "error"); }
  });
  $("#tg-pair")?.addEventListener("click", async () => {
    try {
      const r = await sidecarRequest<{ data: { pairing_code: string } }>(
        "POST", "/api/v1/system/telegram", { action: "pairing_code" },
      );
      const codeEl = $("#tg-pair-code");
      if (codeEl) codeEl.textContent = r.data.pairing_code;
      showToast(`配对码：${r.data.pairing_code}（10 分钟内有效）`, "info");
    } catch (e) { showToast(`生成失败：${e}`, "error"); }
  });
  void refreshTelegramStatus();
}
