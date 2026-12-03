/** Shared type definitions for the desktop UI. */

export interface SidecarStatus {
  healthy: boolean;
  running: boolean;
  restart_count: number;
  restart_limit_reached: boolean;
}

export interface SidecarHttpResponse {
  status: number;
  body: string;
  headers: Record<string, string>;
}

export interface CurrentUser {
  id: string;
  username: string;
  role: string;
}

export interface Task {
  id: string;
  goal: string;
  status: string;
  edition: string;
  created_at: string;
  error?: string | null;
}

export interface TaskStep {
  id: string;
  step_order: number;
  tool_name: string;
  args: Record<string, unknown> | null;
  risk_level: string;
  status: string;
  result: string | null;
  error: string | null;
}

export interface TaskDetail {
  id: string;
  goal: string;
  status: string;
  edition: string;
  risk_level: string | null;
  created_at: string;
  error: string | null;
  steps: TaskStep[];
}

export interface Approval {
  id: string;
  step_run_id?: string;
  task_id?: string;
  tool_name?: string;
  approval_type?: string;
  risk_level?: string;
  status: string;
  requester_principal_id?: string;
  required_quorum?: number;
  resolution_id?: string | null;
  sanitized_args?: Record<string, unknown> | null;
  context?: Record<string, unknown> | null;
}

export interface UnknownOutcome {
  effect_id: string;
  step_run_id: string;
  tool_name: string;
  effect_class: string;
  status: string;
  created_at: string | null;
  before_hash: string | null;
  after_hash: string | null;
}

export interface UnknownOutcomeList {
  items: UnknownOutcome[];
  total: number;
}

export type TaskStatus =
  | "pending"
  | "planning"
  | "awaiting_approval"
  | "executing"
  | "completed"
  | "failed"
  | "cancelled"
  | "unknown_outcome";

export const TERMINAL_STATUSES: string[] = ["completed", "failed", "cancelled"];

export function isTerminal(status: string): boolean {
  return TERMINAL_STATUSES.includes(status);
}

/** Chat message displayed in the conversation flow. */
export interface ChatMessage {
  id: string;
  role: "user" | "agent";
  content: string;
  timestamp: Date;
  /** Associated task (for agent messages). */
  task?: Task;
  taskDetail?: TaskDetail | null;
  approval?: Approval;
}

/**
 * Kernel agent event vocabulary — ported from Pi (MIT).
 * Portions Copyright (c) 2026 Earendil Inc., MIT License.
 * Source: pi-main/packages/agent/src/types.ts:521-551
 */
export type KernelAgentEvent =
  // Agent lifecycle
  | { type: "agent_start" }
  | { type: "agent_end"; messages: unknown[] }
  // Turn lifecycle - a turn is one assistant response + any tool calls/results
  | { type: "turn_start" }
  | { type: "turn_end"; message: unknown; toolResults: unknown[] }
  // Message lifecycle - emitted for system, user, assistant, and toolResult messages
  | { type: "message_start"; message: unknown }
  // Only emitted for assistant messages during streaming
  | { type: "message_update"; message: unknown; assistantMessageEvent: unknown }
  | { type: "message_end"; message: unknown }
  // Tool execution lifecycle
  | { type: "tool_execution_start"; toolCallId: string; toolName: string; args: unknown }
  | { type: "tool_execution_update"; toolCallId: string; toolName: string; args: unknown; partialResult: unknown }
  | {
      type: "tool_execution_end";
      toolCallId: string;
      toolName: string;
      result: unknown;
      isError: boolean;
      /** Milliseconds `execute()` took, measured with a monotonic clock; absent when the tool did not run. */
      durationMs?: number;
    };
