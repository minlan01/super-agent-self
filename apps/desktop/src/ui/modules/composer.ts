/** Input composer — the single bottom input area shared by the welcome and
 *  chat views (auto-resize textarea, send button, model select). */

import { showToast } from "../toast";
import { state } from "../state";
import { sendMessage } from "./send";

export function initComposer() {
  const input = document.getElementById("msg-input") as HTMLTextAreaElement;
  const sendBtn = document.getElementById("btn-send") as HTMLButtonElement;
  const modelSelect = document.getElementById("model-select") as HTMLSelectElement;

  if (!input || !sendBtn) return;

  if (modelSelect) {
    modelSelect.value = state.modelProvider;
    modelSelect.addEventListener("change", () => {
      state.modelProvider = modelSelect.value;
      localStorage.setItem("ss-model", state.modelProvider);
      // U9: feedback on switch
      const labels: Record<string, string> = {
        deepseek: "DeepSeek（云端）", glm: "智谱 GLM（云端）", kimi: "Kimi（云端）",
        llamacpp: "llama.cpp（本地）", ollama: "Ollama（本地）",
      };
      showToast(`已切换到 ${labels[state.modelProvider] ?? state.modelProvider}`, "info");
    });
  }

  function autoResize() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 200)}px`;
  }

  input.addEventListener("input", () => {
    autoResize();
    sendBtn.disabled = input.value.trim().length === 0;
  });

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage(input.value);
      input.value = "";
      autoResize();
      sendBtn.disabled = true;
    }
  });

  sendBtn.addEventListener("click", () => {
    sendMessage(input.value);
    input.value = "";
    autoResize();
    sendBtn.disabled = true;
  });
}
