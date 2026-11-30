/** Sidecar API client — wraps Tauri IPC for HTTP-over-named-pipe. */

import { invoke } from "@tauri-apps/api/core";
import type { SidecarHttpResponse, SidecarStatus } from "./types";

const TOKEN_KEY = "ss-token";

let authToken: string | null = null;

export function setToken(token: string | null) {
  authToken = token;
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable — keep in-memory only */
  }
}

export function getToken(): string | null {
  if (authToken) return authToken;
  try {
    authToken = localStorage.getItem(TOKEN_KEY);
  } catch {
    /* ignore */
  }
  return authToken;
}

export async function sidecarRequest<T>(
  method: string,
  path: string,
  body?: unknown,
): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (authToken) headers.Authorization = `Bearer ${authToken}`;
  const response = await invoke<SidecarHttpResponse>("http_via_sidecar", {
    method,
    path,
    body,
    headers,
  });
  let parsed: T;
  try {
    parsed = JSON.parse(response.body || "{}") as T;
  } catch {
    throw new Error(`服务返回无效数据 (HTTP ${response.status})`);
  }
  if (response.status >= 400) {
    const data = parsed as { detail?: string; message?: string };
    throw new Error(translateError(response.status, data.detail ?? data.message ?? ""));
  }
  return parsed;
}

/** U5: translate raw HTTP errors into user-friendly Chinese messages. */
function translateError(status: number, detail: string): string {
  const map: Record<number, string> = {
    400: "请求有误，请检查输入",
    401: "登录已过期，请重新登录",
    403: "没有权限执行此操作",
    404: "找不到请求的资源",
    409: "操作冲突，请刷新后重试",
    413: "内容过大",
    429: "操作过于频繁，请稍后再试",
    500: "服务内部错误，请稍后重试或重启应用",
    502: "上游服务不可用",
    503: "服务正在启动中，请稍等",
  };
  const base = map[status] ?? `请求失败 (HTTP ${status})`;
  // keep useful backend detail if it's already Chinese or a short code
  if (detail && (detail.length < 60 || /[\u4e00-\u9fff]/.test(detail))) {
    return `${base}：${detail}`;
  }
  return base;
}

export async function getSidecarStatus(): Promise<SidecarStatus> {
  return invoke<SidecarStatus>("sidecar_status");
}

// ── Streaming chat (direct HTTP + Tauri event stream) ──────────────
// Two transports, tried in order:
//   1. direct fetch — browser/web-test (server on localhost:8765)
//   2. Tauri pipe streaming — packaged desktop (sidecar random port);
//      Rust polls the sidecar and emits http-stream-{id} events
// Either failing falls back to the one-shot sidecar request.

/** Base URL for direct-HTTP access to the sidecar (web-test/browser mode). */
export const DIRECT_BASE = "http://localhost:8765";

export interface StreamChatEvents {
  onToken?: (token: string) => void;
  onReply?: (reply: string) => void;
  onTaskCreated?: (taskId: string, reply: string) => void;
}

interface SseDispatcher {
  feedLine(line: string): void;
  /** Returns full text, or null when nothing usable was received. */
  finish(): string | null;
}

function makeSseDispatcher(events: StreamChatEvents): SseDispatcher {
  let full = "";
  let gotPayload = false;
  let stopped = false;

  return {
    feedLine(line: string) {
      if (stopped || !line.startsWith("data: ")) return;
      const payload = line.slice(6).trim();
      if (!payload || payload === "[DONE]") return;
      let evt: { type?: string; data?: { token?: string; reply?: string; task_id?: string } };
      try {
        evt = JSON.parse(payload);
      } catch {
        return;
      }
      if (evt.type === "llm.token" && typeof evt.data?.token === "string") {
        gotPayload = true;
        full += evt.data.token;
        events.onToken?.(evt.data.token);
      } else if (evt.type === "task.created" && evt.data) {
        gotPayload = true;
        events.onTaskCreated?.(
          String(evt.data.task_id ?? ""),
          String(evt.data.reply ?? ""),
        );
      } else if (
        (evt.type === "llm.complete" || evt.type === "chat.reply") &&
        typeof evt.data?.reply === "string"
      ) {
        gotPayload = true;
        if (!full) full = evt.data.reply;
        events.onReply?.(evt.data.reply);
      } else if (evt.type === "error") {
        // mid-stream failure: keep whatever was already displayed
        stopped = true;
      }
    },
    finish() {
      return gotPayload ? full : null;
    },
  };
}

function chatStreamBody(
  message: string,
  userId: string,
  provider: string,
  uiContext?: Record<string, unknown>,
): string {
  return JSON.stringify({
    message,
    user_id: userId,
    edition: "personal",
    provider,
    ...(uiContext ? { ui_context: uiContext } : {}),
  });
}

async function streamViaDirectHttp(
  message: string,
  userId: string,
  provider: string,
  events: StreamChatEvents,
  uiContext?: Record<string, unknown>,
): Promise<string | null> {
  const token = getToken();
  let resp: Response;
  try {
    resp = await fetch(`${DIRECT_BASE}/api/v1/chat/stream`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: chatStreamBody(message, userId, provider, uiContext),
    });
  } catch {
    return null; // direct HTTP unavailable — try Tauri transport
  }
  if (!resp.ok || !resp.body) return null;

  const disp = makeSseDispatcher(events);
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const line of lines) disp.feedLine(line);
  }
  return disp.finish();
}

async function streamViaTauriEvents(
  message: string,
  userId: string,
  provider: string,
  events: StreamChatEvents,
  uiContext?: Record<string, unknown>,
): Promise<string | null> {
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    const { listen } = await import("@tauri-apps/api/event");
    const raw = crypto.randomUUID?.() ?? `s${Date.now()}-${Math.random().toString(36).slice(2)}`;
    const streamId = raw.replace(/[^a-zA-Z0-9-]/g, "");
    const base = `http-stream-${streamId}`;

    const disp = makeSseDispatcher(events);
    const unChunk = await listen<string>(base, (ev) => disp.feedLine(String(ev.payload)));
    const unDone = await listen(`${base}-done`, () => { /* completion signal */ });
    try {
      const token = getToken();
      const headers: Record<string, string> = {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      };
      if (token) headers.Authorization = `Bearer ${token}`;
      await invoke("http_stream_via_sidecar", {
        method: "POST",
        path: "/api/v1/chat/stream",
        body: JSON.parse(chatStreamBody(message, userId, provider, uiContext)),
        headers,
        streamId,
      });
    } finally {
      unChunk();
      unDone();
    }
    return disp.finish();
  } catch {
    return null; // not running under real Tauri (or stream failed)
  }
}

/**
 * POST /api/v1/chat/stream and dispatch SSE events.
 * Returns the full streamed text, or null when streaming is unavailable —
 * callers must fall back to the one-shot sidecar request.
 */
export async function streamChatRequest(
  message: string,
  userId: string,
  provider: string,
  events: StreamChatEvents,
  uiContext?: Record<string, unknown>,
): Promise<string | null> {
  const viaHttp = await streamViaDirectHttp(message, userId, provider, events, uiContext);
  if (viaHttp !== null) return viaHttp;
  return streamViaTauriEvents(message, userId, provider, events, uiContext);
}
