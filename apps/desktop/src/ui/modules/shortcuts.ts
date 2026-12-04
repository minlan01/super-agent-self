// Portions Copyright (c) 2026 OpenClaw Foundation, MIT License. Source: openclaw src/shared/keyboard-shortcuts.ts
export type KeyboardShortcutModifier = "mod" | "ctrl" | "shift" | "alt";
export type KeyboardShortcutDefinition<Key extends string = string> = {
  readonly modifiers: readonly KeyboardShortcutModifier[];
  readonly key: Key;
  readonly platformSpecific?: boolean;
};

export type KeyboardShortcutEvent = {
  readonly key: string;
  readonly code: string;
  readonly keyCode: number;
  readonly isComposing: boolean;
  readonly metaKey: boolean;
  readonly ctrlKey: boolean;
  readonly altKey: boolean;
  readonly shiftKey: boolean;
};

export function createKeyboardShortcutMatcher() {
  const patterns = {
    apple: /Mac|iPhone|iPad|iPod/u,
    asciiKey: /^[a-z0-9]$/,
    letterCode: /^Key([A-Z])$/,
    digitCode: /^Digit([0-9])$/,
    printableAscii: /^[\x20-\x7e]$/u,
  };
  return {
    isApplePlatform(this: void, platform = globalThis.navigator?.platform ?? ""): boolean {
      return patterns.apple.exec(platform) !== null;
    },
    resolveAsciiShortcutKey(this: void, event: KeyboardShortcutEvent): string | null {
      if (event.isComposing || event.keyCode === 229) {
        return null;
      }
      const key = event.key.toLowerCase();
      if (patterns.asciiKey.exec(key) !== null) {
        return key;
      }
      const point = event.key.codePointAt(0);
      if (
        event.altKey ||
        event.key === "Dead" ||
        event.key.length !== (point !== undefined && point > 0xffff ? 2 : 1)
      ) {
        return null;
      }
      // Preserve character-based Latin shortcuts; non-Latin layouts fall back
      // to the physical key.
      const letter = patterns.letterCode.exec(event.code)?.[1];
      if (letter) {
        return letter.toLowerCase();
      }
      return !event.shiftKey ? (patterns.digitCode.exec(event.code)?.[1] ?? null) : null;
    },
    matchesKeyboardShortcut(
      this: void,
      combo: KeyboardShortcutDefinition,
      event: KeyboardShortcutEvent,
      applePlatform: boolean,
      asciiKey: string | null,
    ): boolean {
      if (event.isComposing || event.key === "Dead" || event.keyCode === 229) {
        return false;
      }
      const wantsMod = combo.modifiers.includes("mod");
      const wantsCtrl = combo.modifiers.includes("ctrl");
      const primaryModifierMatches = wantsMod
        ? event.metaKey !== event.ctrlKey &&
          (!combo.platformSpecific || event.metaKey === applePlatform)
        : !event.metaKey && event.ctrlKey === wantsCtrl;
      // "/" and Backquote ignore Shift: some layouts need Shift to produce "/",
      // and a terminal chord like Ctrl+Shift+` (layouts where the Backquote key
      // is shifted, e.g. producing ~) must keep working.
      const shiftInsensitiveKey = combo.key === "/" || combo.key === "Backquote";
      if (
        !primaryModifierMatches ||
        event.altKey !== combo.modifiers.includes("alt") ||
        (!shiftInsensitiveKey && event.shiftKey !== combo.modifiers.includes("shift"))
      ) {
        return false;
      }
      if (combo.key === "/") {
        if (event.key === "/" || event.key === "?") {
          return true;
        }
        // Physical fallback only for non-Latin layouts. Latin layouts that put a
        // different printable on the Slash key (German "-") keep that chord's own
        // meaning.
        return event.code === "Slash" && patterns.printableAscii.exec(event.key) === null;
      }
      if (combo.key === "Backquote" || combo.key === "Comma") {
        return event.code === combo.key;
      }
      if (
        combo.key === "Enter" ||
        combo.key === "Escape" ||
        combo.key === "ArrowUp" ||
        combo.key === "ArrowDown" ||
        combo.key === "ArrowLeft" ||
        combo.key === "ArrowRight"
      ) {
        return event.key === combo.key;
      }
      // Only Command+Option uses physical letters; Ctrl+Alt may be AltGr text.
      if (asciiKey !== null || !event.metaKey || !event.altKey) {
        return asciiKey === combo.key;
      }
      return event.code === `Key${combo.key.toUpperCase()}`;
    },
  };
}

export const { isApplePlatform, resolveAsciiShortcutKey, matchesKeyboardShortcut } =
  createKeyboardShortcutMatcher();
