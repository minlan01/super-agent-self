/** Welcome page: time-based greeting, mode switch, suggestion cards. */

import { $, $$, state } from "../state";
import { sendMessage } from "./send";

export function initWelcome() {
  const hour = new Date().getHours();
  let greeting = "有什么我能帮你的吗？";
  if (hour >= 5 && hour < 11) greeting = "早上好呀";
  else if (hour >= 11 && hour < 14) greeting = "中午好，吃饭了吗";
  else if (hour >= 14 && hour < 18) greeting = "下午好呀，接下来交给我吧";
  else if (hour >= 18 && hour < 23) greeting = "晚上好，今天辛苦了";
  else greeting = "夜深了，注意休息";

  $("#greeting")!.textContent = greeting;

  // Mode switch
  $$(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".mode-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.currentMode = (btn.dataset.mode ?? "chat") as "chat" | "work";
      updateModeLabels();
    });
  });

  // Suggestion cards
  $$(".suggestion-card").forEach((card) => {
    card.addEventListener("click", () => {
      const prompt = card.dataset.prompt ?? "";
      if (prompt) sendMessage(prompt);
    });
  });

  updateModeLabels();
}

export function updateModeLabels() {
  const label = state.currentMode === "chat" ? "💬 对话" : "🔧 工作";
  const el = $("#current-mode-label");
  if (el) el.textContent = label;
}
