import { describe, expect, it } from "vitest";

import {
  AI_ACTIVITY_IDLE_AFTER_MS,
  AI_ACTIVITY_WINDOW_MS,
  classifyTool,
  createActivityTracker,
} from "./activity";

describe("createActivityTracker", () => {
  it("reports idle with no records", () => {
    const tracker = createActivityTracker({ now: () => 1000 });
    expect(tracker.snapshot()).toEqual({
      state: "idle",
      label: "空闲",
      detail: "",
      count: 0,
      elapsedS: 0,
    });
  });

  it("classifies a single tool call as busy", () => {
    let t = 1000;
    const tracker = createActivityTracker({ now: () => t });
    tracker.record("file.read");
    const state = tracker.snapshot();
    expect(state.state).toBe("busy");
    expect(state.label).toBe("正在扫描文件");
    expect(state.count).toBe(1);
    expect(state.detail).toBe("· 1 次工具 · 0s");
  });

  it("drops records older than the activity window", () => {
    let t = 1000;
    const tracker = createActivityTracker({ now: () => t });
    tracker.record("file.read");
    t += AI_ACTIVITY_WINDOW_MS + 1000;
    expect(tracker.snapshot()).toMatchObject({ state: "idle", label: "空闲", count: 0 });
  });

  it("reports just finished after the idle threshold", () => {
    let t = 1000;
    const tracker = createActivityTracker({ now: () => t });
    tracker.record("file.read");
    t += AI_ACTIVITY_IDLE_AFTER_MS + 1000;
    const state = tracker.snapshot();
    expect(state.state).toBe("idle");
    expect(state.label).toBe("刚完成");
    expect(state.detail).toContain("16s 前停止");
  });

  it("picks the dominant group by vote", () => {
    let t = 1000;
    const tracker = createActivityTracker({ now: () => t });
    tracker.record("web.search");
    tracker.record("web.search");
    tracker.record("file.read");
    tracker.record("web.search");
    const state = tracker.snapshot();
    expect(state.label).toBe("正在上网");
    expect(state.count).toBe(4);
  });

  it("falls back to 处理事务 for unknown tools", () => {
    let t = 1000;
    const tracker = createActivityTracker({ now: () => t });
    tracker.record("delegate.task");
    expect(tracker.snapshot().label).toBe("正在处理事务");
  });

  it("ignores empty tool names", () => {
    let t = 1000;
    const tracker = createActivityTracker({ now: () => t });
    tracker.record("");
    expect(tracker.snapshot().count).toBe(0);
  });

  it("uses explicit timestamps over the injected clock", () => {
    const tracker = createActivityTracker({ now: () => 0 });
    tracker.record("message.send", 500);
    expect(tracker.snapshot().label).toBe("正在回复用户");
  });
});

describe("classifyTool", () => {
  it("maps one tool per group", () => {
    expect(classifyTool("file.search")).toBe("扫描文件");
    expect(classifyTool("checkpoint")).toBe("改动文件");
    expect(classifyTool("shell.execute")).toBe("执行命令");
    expect(classifyTool("api.call")).toBe("上网");
    expect(classifyTool("doc.index")).toBe("调取记忆");
    expect(classifyTool("clarify")).toBe("推送界面");
    expect(classifyTool("ocr.read")).toBe("处理多媒体");
    expect(classifyTool("message.send")).toBe("回复用户");
  });

  it("maps unknown tools to 处理事务", () => {
    expect(classifyTool("mcp.connect")).toBe("处理事务");
  });
});
