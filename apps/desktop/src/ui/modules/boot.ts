/** Boot: DOMContentLoaded wiring for every UI module (bindings, timers,
 *  shortcuts, session restore). */

import { sidecarRequest, getToken, setToken } from "../api";
import type { CurrentUser } from "../types";
import { showToast } from "../toast";
import { $, state } from "../state";
import { refreshSidecar, login, register, enterApp } from "./auth";
import { updateModeLabels } from "./welcome";
import { initAttachments } from "./attachments";
import { sendMessage } from "./send";
import { toggleWakeMode } from "./voice";
import { toggleQuickMenu } from "./quick";
import { setSpeakButtons, toggleAutoSpeak } from "./speak";
import { toggleEstop } from "./task-actions";
import { initSchedulePanel, loadScheduledList } from "./schedule";
import { initTelegramPanel } from "./telegram";
import { toggleNotificationPanel, refreshBadges } from "./notifications";
import { initCapabilitiesPanel } from "./capabilities";
import { showWelcomeView, initNewTask } from "./views";
import { initTheme, toggleTheme } from "./theme";
import { initSearch } from "./search";
import { initSettings } from "./settings";
import { initComposer } from "./composer";
import { initSSE } from "./sse";
import { initSidebarCollapse } from "./sidebar-collapse";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initSearch();
  initSettings();
  initComposer();
  initNewTask();

  // Auth
  $("#auth-form")!.addEventListener("submit", (e) => {
    e.preventDefault();
    const u = ($("#username") as HTMLInputElement).value.trim();
    const p = ($("#password") as HTMLInputElement).value;
    login(u, p).catch((err) => showToast(`登录失败：${err}`, "error"));
  });

  $("#btn-register")!.addEventListener("click", () => {
    const u = ($("#username") as HTMLInputElement).value.trim();
    const p = ($("#password") as HTMLInputElement).value;
    if (!u || p.length < 8) {
      showToast("用户名至少 3 字符，密码至少 8 字符", "error");
      return;
    }
    register(u, p).catch((err) =>
      showToast(`注册失败：${err}`, "error"),
    );
  });

  $("#btn-theme")!.addEventListener("click", toggleTheme);

  // Voice wake toggle
  $("#btn-mic")?.addEventListener("click", toggleWakeMode);

  // Attachments: ＋ button + drag & drop (E11)
  initAttachments();

  // Quick commands (E12)
  $("#btn-quick")?.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleQuickMenu(e.currentTarget as HTMLElement);
  });

  // Auto-speak toggle (F3-2)
  setSpeakButtons();
  $("#btn-speak")?.addEventListener("click", toggleAutoSpeak);

  // G1: E-Stop button
  $("#estop-btn")?.addEventListener("click", () => void toggleEstop());

  // U2: composer mode label is clickable to toggle chat/work
  $("#current-mode-label")?.addEventListener("click", () => {
    state.currentMode = state.currentMode === "chat" ? "work" : "chat";
    updateModeLabels();
    showToast(`已切换到${state.currentMode === "chat" ? "对话" : "工作"}模式`, "info");
  });

  // G3: heartbeat — ping on login to activate (it only starts when queried)
  void sidecarRequest("GET", "/api/v1/system/heartbeat").catch(() => {});

  // G4: scheduled tasks sidebar
  initSchedulePanel();
  void loadScheduledList();

  // G5: Telegram settings panel
  initTelegramPanel();

  // G9: notification bell
  $("#btn-notifications")?.addEventListener("click", (e) => {
    e.stopPropagation();
    void toggleNotificationPanel();
  });

  // G10: capabilities panel (slots + templates)
  initCapabilitiesPanel();

  // G8: About — dynamic version + tool count from /health
  void sidecarRequest<{ version?: string; tool_count?: number }>("GET", "/health").then((h) => {
    const ver = $("#about-version");
    if (ver && h.version) ver.textContent = `v${h.version} · 本地优先 AI 助手`;
    const tools = $("#about-tools");
    if (tools && h.tool_count) tools.textContent = String(h.tool_count);
  }).catch(() => {});

  // Health
  void refreshSidecar();
  setInterval(() => void refreshSidecar(), 10000);

  // Session restore — token persisted by setToken (localStorage ss-token)
  const storedToken = getToken();
  if (storedToken) {
    sidecarRequest<{ data: CurrentUser }>("GET", "/api/v1/auth/me")
      .then((resp) => {
        state.authToken = storedToken;
        state.currentUser = resp.data;
        enterApp(resp.data);
      })
      .catch(() => setToken(null)); // stale token — show login overlay
  }

  // Badges
  setInterval(() => {
    if (state.currentUser) void refreshBadges();
  }, 8000);

  // C4: Ctrl+B toggles sidebar collapse (state persisted in localStorage)
  initSidebarCollapse();

  // Keyboard shortcuts
  document.addEventListener("keydown", (e) => {
    // E9: screenshot → vision analysis
    if (e.ctrlKey && e.shiftKey && (e.key === "S" || e.key === "s")) {
      e.preventDefault();
      if (state.currentUser) {
        showToast("📸 截图分析已触发", "info");  // U15: user feedback
        void sendMessage(
          "请先用 screen.capture 截取我当前的屏幕，然后用 vision.analyze 分析截图内容并简要告诉我画面上有什么。",
        );
      }
      return;
    }
    if ((e.ctrlKey || e.metaKey) && e.key === "n") {
      e.preventDefault();
      // U4/N1: confirm before clearing (consistent with sidebar + button)
      const msgs = $("#chat-messages");
      if (msgs && msgs.children.length > 0 && !window.confirm("确定要开始新对话吗？当前聊天记录将被清除。")) return;
      showWelcomeView();
      $("#chat-messages")!.innerHTML = "";
    }
    if ((e.ctrlKey || e.metaKey) && e.key === "k") {
      e.preventDefault();
      const overlay = $("#search-overlay");
      if (overlay?.classList.contains("hidden")) {
        $("#sidebar-search")?.click();
      } else {
        overlay?.classList.add("hidden");
      }
    }
  });
});
