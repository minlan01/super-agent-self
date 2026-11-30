/** Send pipeline: user message → chat streaming / task creation + polling. */

import { sidecarRequest, streamChatRequest } from "../api";
import { showToast } from "../toast";
import { $, state } from "../state";
import { renderAttachmentChips } from "./attachments";
import { showChatView } from "./views";
import { addMessage, typewriterEffect } from "./messages";
import { startTaskPolling } from "./polling";

export async function sendMessage(text: string) {
  if (!text.trim()) return;

  // fold pending attachments into the outgoing message
  if (state.pendingAttachments.length) {
    const blocks = state.pendingAttachments.map(
      (a) => `[附件 ${a.name}]\n${a.content}`,
    );
    text = `${blocks.join("\n\n")}\n\n${text}`;
    state.pendingAttachments.length = 0;
    renderAttachmentChips();
  }

  // Switch to chat view
  showChatView();

  // User bubble + immediate ack reaction (E4 — OpenClaw ack pattern)
  const userEl = addMessage({
    id: `local-${Date.now()}`,
    role: "user",
    content: text,
    timestamp: new Date(),
  });
  const ackChip = document.createElement("span");
  ackChip.textContent = " 👀";
  ackChip.title = "已收到，正在处理";
  userEl.querySelector(".msg-body")?.append(ackChip);
  setTimeout(() => ackChip.remove(), 2500);

  // Thinking indicator
  const thinkingId = `thinking-${Date.now()}`;
  const thinkingEl = addMessage({
    id: thinkingId,
    role: "agent",
    content: "",
    timestamp: new Date(),
  });
  const body = thinkingEl.querySelector(".msg-body");
  if (body) {
    body.innerHTML = `<span class="spinner"></span> <span class="muted">${state.currentMode === "chat" ? "思考中" : "正在规划任务"}...</span>`;
  }

  try {
    if (state.currentMode === "work") {
      // B1 steering: a message sent while a task is still running
      // redirects that task instead of creating a new one.
      if (state.taskRunning && state.activeTaskId) {
        thinkingEl.remove();
        try {
          await sidecarRequest(
            "POST",
            `/api/v1/tasks/${encodeURIComponent(state.activeTaskId)}/steer`,
            { message: text },
          );
          addMessage({
            id: `steer-${Date.now()}`,
            role: "agent",
            content: "🔄 已收到新指令，正在调整任务方向...",
            timestamp: new Date(),
          });
        } catch (e) {
          showToast(`转向失败：${e}`, "error");
        }
        return;
      }

      // Work mode: create + execute task
      const taskResp = await sidecarRequest<{ data: { id: string } }>(
        "POST",
        "/api/v1/tasks",
        { goal: text, edition: "personal" },
      );
      const taskId = taskResp.data.id;
      state.activeTaskId = taskId;

      await sidecarRequest(
        "POST",
        `/api/v1/tasks/${encodeURIComponent(taskId)}/execute`,
      );
      state.taskRunning = true;

      // Replace thinking with task message
      thinkingEl.remove();
      addMessage({
        id: taskId,
        role: "agent",
        content: "任务已创建，正在执行...",
        timestamp: new Date(),
      });
      startTaskPolling(taskId);
    } else {
      // Chat mode — prefer real token streaming over direct HTTP; the
      // one-shot path below stays as fallback (sidecar pipe can't stream).
      if (await tryStreamChat(text, thinkingEl)) return;

      const resp = await sidecarRequest<{
        reply: string;
        task_id: string | null;
        action: string;
      }>("POST", "/api/v1/chat", {
        message: text,
        user_id: state.currentUser?.id ?? "default",
        edition: "personal",
        provider: state.modelProvider, // dynamic model switching
        ui_context: currentUiContext(),
      });

      thinkingEl.remove();

      if (resp.reply && !resp.task_id) {
        // Pure chat reply — show with typewriter effect
        const chatEl = addMessage({
          id: `chat-${Date.now()}`,
          role: "agent",
          content: "",
          timestamp: new Date(),
        });
        const chatBody = chatEl.querySelector<HTMLElement>(".msg-body");
        if (chatBody) {
          typewriterEffect(chatBody, resp.reply, 15);
        }
      } else if (resp.task_id && resp.action === "task_created") {
        // LLM decided this is a task
        addMessage({
          id: resp.task_id,
          role: "agent",
          content: resp.reply,
          timestamp: new Date(),
        });
        await sidecarRequest(
          "POST",
          `/api/v1/tasks/${encodeURIComponent(resp.task_id)}/execute`,
        );
        startTaskPolling(resp.task_id);
      }
    }
  } catch (error) {
    thinkingEl.remove();
    const msg = String(error);
    addMessage({
      id: `error-${Date.now()}`,
      role: "agent",
      content: `出错了：${msg}`,
      timestamp: new Date(),
    });
    showToast(msg, "error");
  }
}

/** Stream a chat reply token-by-token via POST /api/v1/chat/stream (SSE).
 *  Returns true when the stream handled the whole turn (tokens displayed or
 *  task flow started); false when the caller should fall back to the
 *  one-shot request. Never leaves a half-rendered state on fallback. */
// ── UI context (E1: report what the user is looking at) ────────────
function currentUiContext(): Record<string, unknown> {
  const welcome = $("#welcome-view");
  const chatVisible = !welcome || !welcome.classList.contains("hidden");
  return {
    mode: state.currentMode,
    view: chatVisible ? "chat" : "welcome",
    model: state.modelProvider,
    conversation: state.currentConversationId,
  };
}

async function tryStreamChat(text: string, thinkingEl: HTMLElement): Promise<boolean> {
  let bubble: HTMLElement | null = null;
  let body: HTMLElement | null = null;
  let handled = false;

  const show = (content: string, append: boolean) => {
    if (!bubble) {
      thinkingEl.remove();
      bubble = addMessage({
        id: `chat-${Date.now()}`,
        role: "agent",
        content: "",
        timestamp: new Date(),
      });
      body = bubble.querySelector<HTMLElement>(".msg-body");
    }
    if (body) {
      body.textContent = append ? (body.textContent ?? "") + content : content;
    }
  };

  const full = await streamChatRequest(
    text,
    state.currentUser?.id ?? "default",
    state.modelProvider,
    {
      onToken: (tok) => show(tok, true),
      onReply: (reply) => {
        if (!body?.textContent) show(reply, false);
      },
      onTaskCreated: (taskId, reply) => {
        if (!taskId) return;
        handled = true;
        thinkingEl.remove();
        addMessage({
          id: taskId,
          role: "agent",
          content: reply || "任务已创建，正在执行...",
          timestamp: new Date(),
        });
        sidecarRequest(
          "POST",
          `/api/v1/tasks/${encodeURIComponent(taskId)}/execute`,
        ).catch(() => {});
        startTaskPolling(taskId);
      },
    },
    currentUiContext(),
  );

  if (handled) return true; // task flow took over
  if (full !== null) {
    const b = body as HTMLElement | null; // body assigned in show() closure
    if (b) b.textContent = full; // normalize to authoritative text
    else show(full, false);
    return true;
  }
  return false; // nothing streamed — caller falls back cleanly
}
