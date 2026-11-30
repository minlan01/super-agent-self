/** Voice wake word (Web Speech API, best-effort).
 *  Two-stage continuous recognition: say the wake phrase, then dictate the
 *  command — it lands in the input box ready to send. */

import { sidecarRequest } from "../api";
import { showToast } from "../toast";
import { $, state } from "../state";

const WAKE_PHRASE = "小助手";

export function activeTextarea(): HTMLTextAreaElement | null {
  return $("#msg-input");
}

function getSpeechRecognition(): any | null {
  const w = window as any;
  return w.SpeechRecognition || w.webkitSpeechRecognition || null;
}

function setMicButtons(active: boolean) {
  const btn = $("#btn-mic");
  if (btn) {
    btn.style.color = active ? "var(--accent, #4f6ef7)" : "";
    btn.textContent = active ? "🎙" : "🎤";
  }
}

/** Show voice state in the input placeholder so the mode is unmistakable. */
function setVoicePlaceholder(text: string | null) {
  const ta = $("#msg-input") as HTMLTextAreaElement | null;
  if (ta) ta.placeholder = text ?? "发消息...";
}

function stopWakeMode(silent = false) {
  const wasActive = state.wakeActive;
  state.wakeActive = false;
  state.awaitingCommand = false;
  state.restartTimes = [];
  if (state.wakeRecognition) {
    try { state.wakeRecognition.stop(); } catch { /* already stopped */ }
    state.wakeRecognition = null;
  }
  setMicButtons(false);
  setVoicePlaceholder(null);
  if (wasActive && !silent) showToast("语音唤醒已关闭", "info");
  sidecarRequest("POST", "/api/v1/voice/wake-word", { action: "disable" }).catch(() => {});
}

function fillCommand(text: string) {
  state.awaitingCommand = false;
  const ta = activeTextarea();
  if (ta) {
    ta.value = text;
    ta.dispatchEvent(new Event("input", { bubbles: true }));
    ta.focus();
  }
  setVoicePlaceholder("🎤 监听中：说「小助手」唤醒");
}

function startWakeMode() {
  const SR = getSpeechRecognition();
  if (!SR) {
    showToast("此环境不支持语音识别（需要 Chrome/Edge 的 Web Speech API）", "error");
    return;
  }
  stopWakeMode(true);
  state.wakeActive = true;
  const rec = new SR();
  rec.lang = "zh-CN";
  rec.continuous = true;
  rec.interimResults = true; // live preview — the user must SEE it listening
  rec.onresult = (e: any) => {
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const res = e.results[i];
      const text = String(res?.[0]?.transcript ?? "").trim();
      if (!text) continue;
      const isFinal = !!res?.isFinal;

      if (state.awaitingCommand) {
        // dictating the command — live preview, commit on final
        setVoicePlaceholder(`🎧 ${text}`);
        if (isFinal) fillCommand(text);
        continue;
      }

      if (text.includes(WAKE_PHRASE)) {
        const idx = text.indexOf(WAKE_PHRASE);
        const rest = text
          .slice(idx + WAKE_PHRASE.length)
          .replace(/^[，,。.、!！?\s]+/, "");
        if (rest && rest.length >= 2 && isFinal) {
          // "小助手帮我写报告" — wake + command in one breath
          showToast("唤醒成功", "success");
          notifyWakeBackend(text);
          fillCommand(rest);
        } else if (rest && rest.length >= 2) {
          setVoicePlaceholder(`🎧 ${rest}`);
        } else if (isFinal) {
          state.awaitingCommand = true;
          showToast("唤醒成功，请说指令…", "info");
          notifyWakeBackend(text);
          setVoicePlaceholder("🎧 请说指令…");
        }
        // interim wake-word only → wait for the final of this utterance
      }
      // no wake phrase → just ambient speech, ignore
    }
  };
  rec.onerror = (e: any) => {
    const err = e?.error;
    if (err === "not-allowed" || err === "service-not-allowed") {
      showToast("麦克风权限被拒绝：请点击地址栏 🔒/🎤 图标允许后重试", "error");
      stopWakeMode(true);
    } else if (err === "network") {
      showToast("语音服务连接失败：Chrome 需能访问 Google 服务，国内建议改用 Edge 浏览器", "error");
      stopWakeMode(true);
    } else if (err === "audio-capture") {
      showToast("未检测到麦克风设备", "error");
      stopWakeMode(true);
    }
    // "no-speech"/"aborted" are normal in continuous mode — ignore
  };
  rec.onend = () => {
    if (!state.wakeActive) return;
    // engines stop after silence — keep the loop alive, but bail out of
    // rapid-restart loops (broken backend) instead of spinning silently
    const now = Date.now();
    state.restartTimes = state.restartTimes.filter((t) => now - t < 10000);
    state.restartTimes.push(now);
    if (state.restartTimes.length > 5) {
      showToast("语音识别频繁中断（浏览器不支持或网络不可达），已关闭", "error");
      stopWakeMode(true);
      return;
    }
    try { rec.start(); } catch { /* restarting too fast */ }
  };
  try {
    rec.start();
    state.wakeRecognition = rec;
    setMicButtons(true);
    setVoicePlaceholder("🎤 监听中：说「小助手」唤醒");
    showToast('语音唤醒已开启：说"小助手"后再说指令（一口气说也行）', "success");
    sidecarRequest("POST", "/api/v1/voice/wake-word", {
      action: "enable",
      phrase: WAKE_PHRASE,
    }).catch(() => {});
  } catch (err) {
    state.wakeActive = false;
    showToast(`语音唤醒启动失败：${err}`, "error");
  }
}

function notifyWakeBackend(transcript: string) {
  sidecarRequest("POST", "/api/v1/voice/wake-word", {
    action: "trigger",
    source: "browser",
    transcript,
    session_id: state.currentUser?.id ?? "",
  }).catch(() => {});
}

export function toggleWakeMode() {
  if (state.wakeActive) stopWakeMode();
  else startWakeMode();
}
