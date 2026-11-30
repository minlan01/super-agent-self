/** View switching (welcome ↔ chat) + new-task buttons. */

import { $, state } from "../state";

export function showChatView() {
  $("#welcome-view")!.classList.add("hidden");
  $("#chat-view")!.classList.remove("hidden");
}

export function showWelcomeView() {
  $("#chat-view")!.classList.add("hidden");
  $("#welcome-view")!.classList.remove("hidden");
}

// ── New Task / Welcome ───────────────────────────────────────────

export function initNewTask() {
  // U4: confirm before clearing chat history
  const confirmClear = (): boolean => {
    const msgs = $("#chat-messages");
    if (msgs && msgs.children.length > 0) {
      return window.confirm("确定要开始新对话吗？当前聊天记录将被清除。");
    }
    return true;
  };
  $("#sidebar-new")?.addEventListener("click", () => {
    if (!confirmClear()) return;
    showWelcomeView();
    state.activeTaskId = null;
    $("#chat-messages")!.innerHTML = "";
    ($("#msg-input") as HTMLTextAreaElement)?.focus();
  });
  $("#btn-new")?.addEventListener("click", () => {
    if (!confirmClear()) return;
    showWelcomeView();
    state.activeTaskId = null;
    $("#chat-messages")!.innerHTML = "";
  });
}
