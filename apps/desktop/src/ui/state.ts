/** Shared mutable UI state + DOM helpers — single source of truth.
 *  Formerly main.ts module-level variables; every cross-module mutable
 *  binding lives here so modules never redeclare globals. */

import type { Approval, CurrentUser, Task } from "./types";

/** E11: text attachment riding along with the next outgoing message. */
export interface PendingAttachment {
  name: string;
  content: string;
}

interface UiState {
  currentUser: CurrentUser | null;
  currentMode: "chat" | "work";
  currentConversationId: string | null;
  authToken: string | null;
  activeTaskId: string | null;
  /** true while a work-mode task is executing (enables steering) */
  taskRunning: boolean;
  modelProvider: string;
  pendingAttachments: PendingAttachment[];
  /** Voice wake word engine state. */
  wakeRecognition: any;
  wakeActive: boolean;
  awaitingCommand: boolean;
  restartTimes: number[];
  /** F3-2: speak task results when enabled. */
  autoSpeak: boolean;
  /** Badge refresh debounce timer. */
  badgeTimer: number | null;
  /** Sandbox whitelist working copy. */
  sandboxAllowedPaths: string[];
  /** Kernel SSE connection state. */
  sseConnection: EventSource | null;
  kernelSSEAbort: AbortController | null;
  streamingEl: HTMLElement | null;
}

export const state: UiState = {
  currentUser: null,
  currentMode: "chat",
  currentConversationId: null,
  authToken: null,
  activeTaskId: null,
  taskRunning: false,
  modelProvider: localStorage.getItem("ss-model") || "deepseek",
  pendingAttachments: [],
  wakeRecognition: null,
  wakeActive: false,
  awaitingCommand: false,
  restartTimes: [],
  autoSpeak: localStorage.getItem("ss-autospeak") === "1",
  badgeTimer: null,
  sandboxAllowedPaths: [],
  sseConnection: null,
  kernelSSEAbort: null,
  streamingEl: null,
};

/** Approvals seen this session — deduped by id before rendering cards. */
export const pendingApprovals: Approval[] = [];

/** Sidebar task list cache — local search reads it without a round-trip. */
export const taskHistory: Task[] = [];

// ── DOM helpers ──────────────────────────────────────────────────

export const $ = <T extends HTMLElement>(sel: string) =>
  document.querySelector<T>(sel);
export const $$ = <T extends HTMLElement>(sel: string) =>
  Array.from(document.querySelectorAll<T>(sel));
