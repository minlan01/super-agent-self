import { describe, expect, it } from "vitest";

import {
  isApplePlatform,
  matchesKeyboardShortcut,
  resolveAsciiShortcutKey,
  type KeyboardShortcutDefinition,
  type KeyboardShortcutEvent,
} from "./shortcuts";

function ev(overrides: Partial<KeyboardShortcutEvent> = {}): KeyboardShortcutEvent {
  return {
    key: "",
    code: "",
    keyCode: 0,
    isComposing: false,
    metaKey: false,
    ctrlKey: false,
    altKey: false,
    shiftKey: false,
    ...overrides,
  };
}

describe("isApplePlatform", () => {
  it("detects mac platforms", () => {
    expect(isApplePlatform("MacIntel")).toBe(true);
  });

  it("rejects windows platforms", () => {
    expect(isApplePlatform("Win32")).toBe(false);
  });

  it("returns false without a navigator", () => {
    expect(isApplePlatform("")).toBe(false);
  });
});

describe("resolveAsciiShortcutKey", () => {
  it("returns null while composing (IME)", () => {
    expect(resolveAsciiShortcutKey(ev({ key: "к", code: "KeyR", isComposing: true }))).toBeNull();
  });

  it("returns null for IME keyCode 229", () => {
    expect(resolveAsciiShortcutKey(ev({ key: "k", code: "KeyK", keyCode: 229 }))).toBeNull();
  });

  it("resolves lowercase ascii keys", () => {
    expect(resolveAsciiShortcutKey(ev({ key: "k", code: "KeyK" }))).toBe("k");
  });

  it("lowercases uppercase ascii keys", () => {
    expect(resolveAsciiShortcutKey(ev({ key: "K", code: "KeyK" }))).toBe("k");
  });

  it("falls back to the physical key for non-latin layouts", () => {
    expect(resolveAsciiShortcutKey(ev({ key: "к", code: "KeyR" }))).toBe("r");
  });

  it("does not fall back to digits while shift is held", () => {
    // key="8" is an ASCII digit, so the direct ASCII branch wins regardless of
    // Shift; the guarded digit fallback only applies to non-ASCII characters
    // (e.g. a layout where Shift+8 produces "*").
    expect(resolveAsciiShortcutKey(ev({ key: "8", code: "Digit8", shiftKey: true }))).toBe("8");
    expect(resolveAsciiShortcutKey(ev({ key: "*", code: "Digit8", shiftKey: true }))).toBeNull();
    expect(resolveAsciiShortcutKey(ev({ key: "*", code: "Digit8" }))).toBe("8");
  });

  it("returns null for dead keys", () => {
    expect(resolveAsciiShortcutKey(ev({ key: "Dead", code: "KeyK" }))).toBeNull();
  });

  it("returns null while alt is held", () => {
    expect(resolveAsciiShortcutKey(ev({ key: "к", code: "KeyR", altKey: true }))).toBeNull();
  });
});

describe("matchesKeyboardShortcut", () => {
  const combo: KeyboardShortcutDefinition = {
    modifiers: ["mod"],
    key: "k",
    platformSpecific: true,
  };

  it("returns false while composing (IME)", () => {
    expect(
      matchesKeyboardShortcut(
        combo,
        ev({ key: "k", code: "KeyK", ctrlKey: true, isComposing: true }),
        false,
        "k",
      ),
    ).toBe(false);
  });

  it("returns false for IME keyCode 229", () => {
    expect(
      matchesKeyboardShortcut(
        combo,
        ev({ key: "k", code: "KeyK", ctrlKey: true, keyCode: 229 }),
        false,
        "k",
      ),
    ).toBe(false);
  });

  it("matches ctrl on windows", () => {
    expect(
      matchesKeyboardShortcut(combo, ev({ key: "k", code: "KeyK", ctrlKey: true }), false, "k"),
    ).toBe(true);
  });

  it("rejects meta on windows", () => {
    expect(
      matchesKeyboardShortcut(combo, ev({ key: "k", code: "KeyK", metaKey: true }), false, "k"),
    ).toBe(false);
  });

  it("matches meta on mac", () => {
    expect(
      matchesKeyboardShortcut(combo, ev({ key: "k", code: "KeyK", metaKey: true }), true, "k"),
    ).toBe(true);
  });

  it("rejects ctrl on mac", () => {
    expect(
      matchesKeyboardShortcut(combo, ev({ key: "k", code: "KeyK", ctrlKey: true }), true, "k"),
    ).toBe(false);
  });

  it("rejects ctrl and meta held together", () => {
    expect(
      matchesKeyboardShortcut(
        combo,
        ev({ key: "k", code: "KeyK", metaKey: true, ctrlKey: true }),
        false,
        "k",
      ),
    ).toBe(false);
  });

  it("requires shift to match exactly", () => {
    expect(
      matchesKeyboardShortcut(
        combo,
        ev({ key: "K", code: "KeyK", ctrlKey: true, shiftKey: true }),
        false,
        "k",
      ),
    ).toBe(false);
  });

  it("ignores shift for / shortcuts", () => {
    const slash: KeyboardShortcutDefinition = { modifiers: ["mod"], key: "/" };
    expect(
      matchesKeyboardShortcut(
        slash,
        ev({ key: "?", code: "Slash", metaKey: true, shiftKey: true }),
        true,
        null,
      ),
    ).toBe(true);
    expect(
      matchesKeyboardShortcut(
        slash,
        ev({ key: "?", code: "Slash", ctrlKey: true, shiftKey: true }),
        false,
        null,
      ),
    ).toBe(true);
  });

  it("matches backquote by physical code", () => {
    const backquote: KeyboardShortcutDefinition = { modifiers: ["mod"], key: "Backquote" };
    expect(
      matchesKeyboardShortcut(
        backquote,
        ev({ key: "~", code: "Backquote", ctrlKey: true }),
        false,
        null,
      ),
    ).toBe(true);
  });
});
