// Portions Copyright (c) 2026 xiaoyuanda666-ship-it, MIT License. Source: BaiLongma src/ui/brain-ui/app.js:1046-1121
// ── AI 当前正在做什么：派生展示 ────────────────────────────────
// 北极星（[[feedback-ai-be-itself]]）：通信问题靠界面侧派生可视化解决，不逼 AI 学人开口。
// 工作方式：纯被动接收 tool_call 事件流，按工具名归类统计最近 60s 活动，自动推导当前活动标签。
// AI 完全不需要为此多做任何动作；它只管干活，UI 自己把"在干什么"翻译给用户看。
// 本模块是纯逻辑（无 DOM）：record() 喂事件，snapshot() 算出状态对象，渲染留给接线方。

export const AI_ACTIVITY_WINDOW_MS = 60_000;
export const AI_ACTIVITY_IDLE_AFTER_MS = 15_000;

export const AI_TOOL_GROUPS: Readonly<Record<string, ReadonlySet<string>>> = {
  扫描文件: new Set([
    "file.read",
    "file.list",
    "file.locate",
    "file.search",
    "doc.search",
    "session_search",
    "context.recall",
  ]),
  改动文件: new Set([
    "file.edit",
    "file.write_markdown",
    "file.write_docx",
    "file.delete",
    "file.backup",
    "checkpoint",
  ]),
  执行命令: new Set([
    "shell.execute",
    "process.execute",
    "code.run",
    "terminal.write",
    "terminal.open",
    "cron",
    "file.watch",
  ]),
  上网: new Set([
    "web.search",
    "web.extract",
    "browser.open",
    "browser.click",
    "browser.extract_text",
    "api.call",
  ]),
  调取记忆: new Set(["skill.learn", "skill.save", "doc.index", "todo", "tool.search"]),
  推送界面: new Set(["ui.card", "notify", "clarify"]),
  处理多媒体: new Set([
    "vision.analyze",
    "ocr.read",
    "screen.capture",
    "desktop.screenshot",
    "browser.screenshot",
    "clipboard.read",
  ]),
  回复用户: new Set(["message.send"]),
};

export function classifyTool(name: string): string {
  for (const [label, set] of Object.entries(AI_TOOL_GROUPS)) {
    if (set.has(name)) return label;
  }
  return "处理事务";
}

export type ActivityState = {
  state: "idle" | "busy";
  label: string;
  detail: string;
  count: number;
  elapsedS: number;
};

export type ActivityTrackerOptions = {
  now?: () => number;
  windowMs?: number;
  idleAfterMs?: number;
};

export function createActivityTracker(options: ActivityTrackerOptions = {}): {
  record(name: string, ts?: number): void;
  snapshot(): ActivityState;
} {
  const now = options.now ?? Date.now;
  const windowMs = options.windowMs ?? AI_ACTIVITY_WINDOW_MS;
  const idleAfterMs = options.idleAfterMs ?? AI_ACTIVITY_IDLE_AFTER_MS;
  const log: { name: string; ts: number; group: string }[] = [];
  // 活动爆发期首条记录的时间；日志被窗口清空时归零（保持原 aiActivityFirstTs 语义）。
  let firstTs = 0;

  return {
    record(name, ts): void {
      if (!name) return;
      const at = ts ?? now();
      if (log.length === 0) firstTs = at;
      log.push({ name, ts: at, group: classifyTool(name) });
    },

    snapshot(): ActivityState {
      const at = now();
      while (log.length && at - log[0].ts > windowMs) {
        log.shift();
      }
      if (log.length === 0) {
        firstTs = 0;
        return { state: "idle", label: "空闲", detail: "", count: 0, elapsedS: 0 };
      }
      const lastTs = log[log.length - 1].ts;
      if (at - lastTs > idleAfterMs) {
        const ago = Math.round((at - lastTs) / 1000);
        return {
          state: "idle",
          label: "刚完成",
          detail: `${ago}s 前停止`,
          count: log.length,
          elapsedS: ago,
        };
      }
      const counts: Record<string, number> = {};
      for (const e of log) counts[e.group] = (counts[e.group] || 0) + 1;
      let domGroup = "处理事务";
      let domCount = 0;
      for (const [g, c] of Object.entries(counts)) {
        if (c > domCount) {
          domCount = c;
          domGroup = g;
        }
      }
      const elapsed = Math.round((at - (firstTs || lastTs)) / 1000);
      return {
        state: "busy",
        label: `正在${domGroup}`,
        detail: `· ${log.length} 次工具 · ${elapsed}s`,
        count: log.length,
        elapsedS: elapsed,
      };
    },
  };
}
