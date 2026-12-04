// C4: Sidebar collapse — body class + localStorage persistence + Ctrl+B.
// Patterns adapted from BaiLongma src/ui/brain-ui/panel-collapse.js (MIT):
// body-class toggle, localStorage "1"/"0" restore, skip editable targets.
import {
  isApplePlatform,
  matchesKeyboardShortcut,
  resolveAsciiShortcutKey,
} from "./shortcuts";

const STORAGE_KEY = "superself.sidebar-collapsed";
const COLLAPSED_CLASS = "sidebar-collapsed";
const SHORTCUT = { modifiers: ["mod"], key: "b", platformSpecific: true } as const;

export function isSidebarCollapsed(): boolean {
  return document.body.classList.contains(COLLAPSED_CLASS);
}

export function setSidebarCollapsed(collapsed: boolean): void {
  document.body.classList.toggle(COLLAPSED_CLASS, collapsed);
  try {
    localStorage.setItem(STORAGE_KEY, collapsed ? "1" : "0");
  } catch {
    // localStorage unavailable (denied / private mode) — state stays in-memory
  }
}

export function toggleSidebar(): void {
  setSidebarCollapsed(!isSidebarCollapsed());
}

/** Editable targets own Ctrl+B for typing — never toggle the sidebar there. */
export function isEditableTarget(target: EventTarget | null): boolean {
  const el = target as HTMLElement | null;
  return (
    el !== null &&
    (el.tagName === "INPUT" ||
      el.tagName === "TEXTAREA" ||
      el.isContentEditable === true)
  );
}

export function initSidebarCollapse(): void {
  // Restore persisted state; guarded access, default to expanded on failure
  try {
    if (localStorage.getItem(STORAGE_KEY) === "1") setSidebarCollapsed(true);
  } catch {
    // ignore — fall through with sidebar expanded
  }
  window.addEventListener("keydown", (e) => {
    if (isEditableTarget(e.target)) return;
    const apple = isApplePlatform();
    const ascii = resolveAsciiShortcutKey(e);
    if (matchesKeyboardShortcut(SHORTCUT, e, apple, ascii)) {
      e.preventDefault();
      toggleSidebar();
    }
  });
}
