/** Chat message rendering: bubbles, instant display, read-aloud buttons. */

import type { ChatMessage } from "../types";
import { statusLabel, formatTime } from "../labels";
import { showToast } from "../toast";
import { $ } from "../state";
import { speakText } from "./speak";

/** U12: instant display (was fake typewriter that artificially delayed
 * already-received text by ~5s for 1000-char replies). */
export function typewriterEffect(el: HTMLElement, text: string, _speed = 15) {
  el.textContent = text;  // instant — real streaming is handled by SSE
  const container = $("#chat-messages");
  if (container) container.scrollTop = container.scrollHeight;
}

export function addMessage(msg: ChatMessage): HTMLElement {
  const container = $("#chat-messages")!;
  const row = document.createElement("div");
  row.className = `msg-row ${msg.role}`;
  // Set data-task-id from task object OR from the message id itself
  // (work mode creates messages with id=taskId but no task object)
  const taskId = msg.task?.id ?? (msg.role === "agent" && !msg.id.startsWith("local-") && !msg.id.startsWith("chat-") && !msg.id.startsWith("thinking-") && !msg.id.startsWith("error-") ? msg.id : null);
  if (taskId) row.dataset.taskId = taskId;

  const bubble = document.createElement("div");
  bubble.className = "msg-bubble";

    if (msg.role === "agent") {
    const header = document.createElement("div");
    header.className = "msg-header";
    header.innerHTML = `<span class="agent-name">⚡ SuperSelf Agent</span>`;
    if (msg.task) {
      const s = statusLabel(msg.task.status);
      header.innerHTML += `<span class="status-tag ${msg.task.status}">${s.icon} ${s.label}</span>`;
    }

    // U14: hover action bar (copy + read-aloud)
    const actions = document.createElement("span");
    actions.style.cssText = "margin-left:auto;display:flex;gap:4px;opacity:0;transition:opacity .15s";
    row.onmouseenter = () => (actions.style.opacity = "1");
    row.onmouseleave = () => (actions.style.opacity = "0");

    const copyBtn = document.createElement("button");
    copyBtn.textContent = "📋";
    copyBtn.title = "复制这条回复";
    copyBtn.style.cssText = "border:none;background:none;cursor:pointer;font-size:13px";
    copyBtn.addEventListener("click", () => {
      const text = bubble.querySelector<HTMLElement>(".msg-body")?.textContent ?? "";
      void navigator.clipboard.writeText(text).then(() => showToast("已复制", "success"));
    });
    actions.append(copyBtn);

    // F1-7: read-aloud button — plays this bubble's final text via TTS
    const tts = document.createElement("button");
    tts.textContent = "🔊";
    tts.title = "朗读这条回复";
    tts.style.cssText = "border:none;background:none;cursor:pointer;font-size:13px";
    tts.addEventListener("click", () => {
      const text = bubble.querySelector<HTMLElement>(".msg-body")?.textContent ?? "";
      void speakText(text, tts);
    });
    actions.append(tts);
    header.append(actions);
    bubble.append(header);
  }

  const body = document.createElement("div");
  body.className = "msg-body";
  body.textContent = msg.content;
  bubble.append(body);

  const time = document.createElement("div");
  time.className = "msg-time";
  time.textContent = formatTime(msg.timestamp);
  bubble.append(time);

  row.append(bubble);
  container.append(row);
  container.scrollTop = container.scrollHeight;
  return row;
}
