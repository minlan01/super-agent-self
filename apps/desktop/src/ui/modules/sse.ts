/** SSE Real-time Events (v2.0 kernel) — token streaming, tool events,
 *  declarative cards (D7), voice wake relays. */

import { DIRECT_BASE, getToken } from "../api";
import { toolLabel } from "../labels";
import { showToast } from "../toast";
import { state, $ } from "../state";
import { addMessage } from "./messages";
import { sendMessage } from "./send";
import { activeTextarea } from "./voice";

export function initSSE(sessionId: string = "default") {
  // Close existing connection
  if (state.sseConnection) {
    state.sseConnection.close();
    state.sseConnection = null;
  }

  // G2: kernel SSE via fetch POST-style streaming (works in browser AND
  // Tauri webview where localhost:8765 may not be the sidecar port).
  // Same three-tier fallback as chat streaming: direct → Tauri pipe → none.
  startKernelSSEStream(sessionId);
}

async function startKernelSSEStream(sessionId: string) {
  state.kernelSSEAbort = new AbortController();
  const token = getToken();

  // subscribe to the "default" session too — heartbeat/estop/watcher
  // events go there (G3 fix: three session conventions unified)
  const sessions = [sessionId, "default"];

  for (const sess of sessions) {
    void streamKernelEvents(sess, token, state.kernelSSEAbort.signal).catch((e) =>
      console.warn(`[SSE] stream ${sess} ended:`, e),
    );
  }
}

async function streamKernelEvents(sessionId: string, token: string | null, signal: AbortSignal) {
  const base = DIRECT_BASE;
  let resp: Response;
  try {
    resp = await fetch(`${base}/api/v1/kernel/events/${sessionId}`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      signal,
    });
  } catch {
    // Tauri pipe: subscribe via invoke (kernel SSE gets proxied the same way)
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      const { listen } = await import("@tauri-apps/api/event");
      await invoke("http_via_sidecar", {
        method: "GET",
        path: `/api/v1/kernel/events/${sessionId}`,
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      // Note: this returns one frame; for continuous events we listen to
      // the kernel event Tauri channel. For now, poll via GET every 2s.
      const poll = setInterval(async () => {
        try {
          const r = await invoke<{ body: string }>("http_via_sidecar", {
            method: "GET",
            path: `/api/v1/kernel/events/${sessionId}`,
            headers: token ? { Authorization: `Bearer ${token}` } : {},
          });
          // SSE frames parse
          for (const line of r.body.split("\n")) {
            if (line.startsWith("data: ")) {
              try { handleKernelEvent(JSON.parse(line.slice(6))); } catch { /* skip */ }
            }
          }
        } catch { /* poll error */ }
      }, 2000);
      signal.addEventListener("abort", () => clearInterval(poll));
      return;
    } catch {
      console.warn("[SSE] kernel events unavailable in both modes");
      return;
    }
  }
  if (!resp.ok || !resp.body) return;
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const line of lines) {
      if (!line.startsWith("data: ")) continue;
      const payload = line.slice(6).trim();
      if (!payload || payload === "[DONE]") continue;
      try { handleKernelEvent(JSON.parse(payload)); } catch { /* skip */ }
    }
  }
}

function handleKernelEvent(event: { type: string; data?: Record<string, unknown>; turn_id?: string }) {
  switch (event.type) {
    case "llm.intent":
      console.log("[SSE] Intent:", event.data?.intent);
      break;

    case "llm.token":
      // Real-time token streaming
      appendStreamToken(String(event.data?.token ?? ""));
      break;

    case "tool.started":
      console.log("[SSE] Tool started:", event.data?.tool);
      showToolStarted(String(event.data?.tool ?? ""));
      break;

    case "tool.completed":
      console.log("[SSE] Tool completed:", event.data?.tool);
      break;

    case "approval.needed":
      console.log("[SSE] Approval needed:", event.data?.tool);
      showToast(`需要审批: ${event.data?.tool}`, "info");
      break;

    case "turn.completed":
      console.log("[SSE] Turn completed");
      // Real-time completion — no polling needed
      showToast("任务完成", "success");
      break;

    case "turn.failed":
      console.log("[SSE] Turn failed:", event.data?.error);
      showToast(`失败: ${event.data?.error}`, "error");
      break;

    case "voice.wake":
      console.log("[SSE] Voice wake:", event.data?.phrase);
      showToast("我在听，请说指令…", "info");
      activeTextarea()?.focus();
      break;

    case "ui.card": {
      // D7: declarative card rendered into the chat flow
      const card = event.data as { kind?: string; title?: string; text?: string; value?: number; max?: number; choices?: string[]; fields?: Array<{ name?: string; label?: string; type?: string; placeholder?: string }> };
      const el = addMessage({
        id: `card-${Date.now()}`, role: "agent",
        content: "", timestamp: new Date(),
      });
      const body = el.querySelector<HTMLElement>(".msg-body");
      if (!body) break;
      body.innerHTML = "";
      const box = document.createElement("div");
      box.style.cssText = "border:1px solid var(--border,#ddd);border-radius:12px;padding:10px 12px;max-width:340px";
      const title = document.createElement("div");
      title.textContent = `🃏 ${card.title ?? ""}`;
      title.style.cssText = "font-weight:600;margin-bottom:6px";
      box.append(title);
      if (card.kind === "progress") {
        const track = document.createElement("div");
        track.style.cssText = "background:var(--bg-2,#eee);border-radius:6px;height:10px;overflow:hidden";
        const fill = document.createElement("div");
        const pct = Math.min(100, Math.round(((card.value ?? 0) / (card.max ?? 100)) * 100));
        fill.style.cssText = `background:var(--accent,#4f6ef7);height:100%;width:${pct}%`;
        track.append(fill);
        const label = document.createElement("div");
        label.textContent = `${card.value ?? 0} / ${card.max ?? 100}（${pct}%）`;
        label.style.cssText = "font-size:12px;color:var(--muted,#888);margin-top:4px";
        box.append(track, label);
      } else if (card.kind === "info") {
        const text = document.createElement("div");
        text.textContent = card.text ?? "";
        text.style.cssText = "font-size:13px;white-space:pre-wrap";
        box.append(text);
      } else if (card.kind === "choice") {
        const wrap = document.createElement("div");
        wrap.style.cssText = "display:flex;flex-direction:column;gap:6px";
        for (const choice of card.choices ?? []) {
          const btn = document.createElement("button");
          btn.textContent = choice;
          btn.style.cssText = "text-align:left;padding:6px 10px;border:1px solid var(--border,#ddd);border-radius:8px;background:var(--bg-1,#fff);cursor:pointer;font-size:13px";
          btn.onclick = () => void sendMessage(choice);
          wrap.append(btn);
        }
        box.append(wrap);
      } else if (card.kind === "form") {
        // F2-6: multi-field form — submit sends "label: value" lines
        const fields = (card.fields ?? []) as Array<{ name?: string; label?: string; type?: string; placeholder?: string }>;
        const inputs: Array<{ label: string; el: HTMLInputElement }> = [];
        for (const f of fields) {
          const rowLine = document.createElement("div");
          rowLine.style.cssText = "display:flex;flex-direction:column;gap:2px;margin-bottom:6px";
          const lab = document.createElement("label");
          lab.textContent = f.label ?? f.name ?? "";
          lab.style.cssText = "font-size:12px;color:var(--muted,#888)";
          const input = document.createElement("input");
          input.type = f.type === "number" ? "number" : f.type === "date" ? "date" : "text";
          input.placeholder = f.placeholder ?? "";
          input.style.cssText = "padding:6px 8px;border:1px solid var(--border,#ddd);border-radius:8px;font-size:13px";
          rowLine.append(lab, input);
          box.append(rowLine);
          inputs.push({ label: f.label ?? f.name ?? "", el: input });
        }
        const submit = document.createElement("button");
        submit.textContent = "提交";
        submit.style.cssText = "padding:6px 14px;border:none;border-radius:8px;background:var(--accent,#4f6ef7);color:#fff;cursor:pointer;font-size:13px";
        submit.onclick = () => {
          const parts = inputs
            .filter((i) => i.el.value.trim())
            .map((i) => `${i.label}: ${i.el.value.trim()}`);
          if (!parts.length) {
            showToast("请至少填写一个字段", "error");
            return;
          }
          void sendMessage(parts.join("\n"));
        };
        box.append(submit);
      }
      body.append(box);
      break;
    }

    case "heartbeat":
      break; // Keep-alive, ignore

    default:
      // Unknown event type — ignore
      break;
  }
}

// ── SSE helper: append streaming token to active message ───────

function appendStreamToken(token: string) {
  // Find the last "thinking" message and append tokens to it
  const messages = $("#chat-messages");
  if (!messages) return;

  if (!state.streamingEl || !state.streamingEl.isConnected) {
    // Create a new streaming message
    state.streamingEl = addMessage({
      id: `stream-${Date.now()}`,
      role: "agent",
      content: "",
      timestamp: new Date(),
    });
  }

  const body = state.streamingEl.querySelector(".msg-body");
  if (body) {
    body.textContent += token;
  }

  messages.scrollTop = messages.scrollHeight;
}

function showToolStarted(toolName: string) {
  // Show a brief toast when a tool starts
  const { icon, label } = toolLabel(toolName);
  showToast(`${icon} ${label}...`, "info", 2000);
}
