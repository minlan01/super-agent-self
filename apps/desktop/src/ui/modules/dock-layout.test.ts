import * as dockLayoutModule from "./dock-layout";
import { createDockPanelLayout } from "./dock-layout";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

const STORAGE_KEY = "test.panel.v1";

function makeStorage() {
  const map = new Map<string, string>();
  const storage = {
    getItem: (key: string): string | null => map.get(key) ?? null,
    setItem: (key: string, value: string): void => {
      map.set(key, value);
    },
    removeItem: (key: string): void => {
      map.delete(key);
    },
  };
  return { storage, map };
}

function makeStore() {
  return createDockPanelLayout({
    storageKey: STORAGE_KEY,
    minHeight: 140,
    minWidth: 320,
    defaultDock: "bottom",
    supportedDocks: ["bottom", "right"],
    defaultHeight: 320,
    defaultWidth: 520,
  });
}

describe("createDockPanelLayout", () => {
  beforeEach(() => {
    (globalThis as { localStorage?: unknown }).localStorage = makeStorage().storage;
  });

  afterEach(() => {
    delete (globalThis as { localStorage?: unknown }).localStorage;
  });

  it("returns defaults when nothing is stored", () => {
    expect(makeStore().load()).toEqual({
      open: false,
      dock: "bottom",
      height: 320,
      width: 520,
    });
  });

  it("reads back a stored valid layout", () => {
    const { storage, map } = makeStorage();
    (globalThis as { localStorage?: unknown }).localStorage = storage;
    map.set(STORAGE_KEY, JSON.stringify({ open: true, dock: "right", height: 400, width: 600 }));
    expect(makeStore().load()).toEqual({
      open: true,
      dock: "right",
      height: 400,
      width: 600,
    });
  });

  it("falls back to the default dock for unsupported docks", () => {
    const { storage, map } = makeStorage();
    (globalThis as { localStorage?: unknown }).localStorage = storage;
    map.set(STORAGE_KEY, JSON.stringify({ open: true, dock: "top", height: 400, width: 600 }));
    const layout = makeStore().load();
    expect(layout.dock).toBe("bottom");
    expect(layout.open).toBe(true);
    expect(layout.height).toBe(400);
    expect(layout.width).toBe(600);
  });

  it("clamps an oversized height to the max height", () => {
    const store = makeStore();
    const { storage, map } = makeStorage();
    (globalThis as { localStorage?: unknown }).localStorage = storage;
    map.set(STORAGE_KEY, JSON.stringify({ height: 99999 }));
    // Node has no innerHeight, so the clamp falls back to 800 * 0.8 = 640.
    expect(store.load().height).toBe(640);
    expect(store.load().height).toBe(store.maxHeight());
  });

  it("falls back to the default height below the minimum instead of the minimum", () => {
    const { storage, map } = makeStorage();
    (globalThis as { localStorage?: unknown }).localStorage = storage;
    map.set(STORAGE_KEY, JSON.stringify({ height: 10 }));
    // clampSize semantics: value >= min ? value : fallback, so 10 < 140 -> 320, not 140.
    expect(makeStore().load().height).toBe(320);
  });

  it("falls back to default sizes for NaN, string, and negative values", () => {
    const { storage, map } = makeStorage();
    (globalThis as { localStorage?: unknown }).localStorage = storage;
    // JSON.stringify serializes NaN as null, which clampSize rejects like any non-number.
    map.set(STORAGE_KEY, JSON.stringify({ height: Number.NaN }));
    expect(makeStore().load().height).toBe(320);
    map.set(STORAGE_KEY, JSON.stringify({ height: "400" }));
    expect(makeStore().load().height).toBe(320);
    map.set(STORAGE_KEY, JSON.stringify({ height: -50 }));
    expect(makeStore().load().height).toBe(320);
  });

  it("returns defaults for malformed JSON without throwing", () => {
    const { storage, map } = makeStorage();
    (globalThis as { localStorage?: unknown }).localStorage = storage;
    map.set(STORAGE_KEY, "{not valid json");
    expect(makeStore().load()).toEqual({
      open: false,
      dock: "bottom",
      height: 320,
      width: 520,
    });
  });

  it("round-trips save then load", () => {
    const store = makeStore();
    store.save({ open: true, dock: "right", height: 400, width: 600 });
    expect(store.load()).toEqual({ open: true, dock: "right", height: 400, width: 600 });
  });

  it("does not throw when saving without localStorage", () => {
    const store = makeStore();
    delete (globalThis as { localStorage?: unknown }).localStorage;
    expect(() => store.save({ open: true, dock: "bottom", height: 300, width: 400 })).not.toThrow();
  });

  it("exports only the factory, without OpenClaw panel preset instances", () => {
    expect(typeof createDockPanelLayout).toBe("function");
    expect(Object.keys(dockLayoutModule)).toEqual(["createDockPanelLayout"]);
  });
});
