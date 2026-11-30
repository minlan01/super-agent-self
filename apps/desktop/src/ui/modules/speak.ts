/** Auto-speak toggle (F3-2) + TTS read-aloud (F1-7). */

import { DIRECT_BASE } from "../api";
import { showToast } from "../toast";
import { $, state } from "../state";

export function setSpeakButtons() {
  const btn = $("#btn-speak");
  if (btn) {
    btn.style.color = state.autoSpeak ? "var(--accent,#4f6ef7)" : "";
    btn.textContent = state.autoSpeak ? "🔊" : "🔈";
  }
}

export function toggleAutoSpeak() {
  state.autoSpeak = !state.autoSpeak;
  try { localStorage.setItem("ss-autospeak", state.autoSpeak ? "1" : "0"); } catch { /* ignore */ }
  setSpeakButtons();
  showToast(state.autoSpeak ? "自动播报已开启：任务完成后朗读结果" : "自动播报已关闭", "info");
}

/** TTS read-aloud (F1-7: reuses the /voice/tts/audio endpoint) */
export async function speakText(text: string, btn?: HTMLElement) {
  const setBtn = (s: string) => {
    if (btn && btn.tagName === "BUTTON") btn.textContent = s;
  };
  const content = (text || "").trim().slice(0, 500);
  if (!content) {
    showToast("没有可朗读的内容", "error");
    return;
  }
  setBtn("⏳");
  try {
    // same-origin request carries the auth cookie; the endpoint streams a wav
    const audio = new Audio(`/api/v1/voice/tts/audio?text=${encodeURIComponent(content)}`);
    audio.onerror = () => showToast("朗读失败（TTS 引擎不可用）", "error");
    await audio.play();
    setBtn("🔊");
    return;
  } catch {
    // web-test cross-origin fallback: direct fetch to the known port
    try {
      const audio = new Audio(
        `${DIRECT_BASE}/api/v1/voice/tts/audio?text=${encodeURIComponent(content)}`,
      );
      audio.onerror = () => showToast("朗读失败（TTS 引擎不可用）", "error");
      await audio.play();
    } catch {
      showToast("朗读失败", "error");
    }
  }
  setBtn("🔊");
}
