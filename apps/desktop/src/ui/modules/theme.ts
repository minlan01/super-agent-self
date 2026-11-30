/** Theme: three-state cycle light (宣纸) → dark (墨蓝) → classic (旧豆包).
 *  Persisted in localStorage "ss-theme" via data-theme on <html>. */

import { $ } from "../state";

const THEMES = ["light", "dark", "classic"] as const;
type Theme = (typeof THEMES)[number];

/** Display names for the three themes shipped in theme.css. */
const THEME_NAMES: Record<Theme, string> = {
  light: "宣纸",
  dark: "墨蓝",
  classic: "经典豆包",
};

const THEME_ICONS: Record<Theme, string> = {
  light: "☀️",
  dark: "🌙",
  classic: "🫘",
};

/** Legacy mapping: old "dark" stays dark, "light" (or anything unknown) → light. */
function normalizeTheme(value: string | null): Theme {
  return value === "dark" || value === "classic" ? value : "light";
}

export function initTheme() {
  const saved = normalizeTheme(localStorage.getItem("ss-theme"));
  document.documentElement.setAttribute("data-theme", saved);
  updateThemeButton(saved);
}

export function toggleTheme() {
  const current = normalizeTheme(document.documentElement.getAttribute("data-theme"));
  const next = THEMES[(THEMES.indexOf(current) + 1) % THEMES.length];
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("ss-theme", next);
  updateThemeButton(next);
}

function updateThemeButton(theme: Theme) {
  const btn = $("#btn-theme");
  if (btn) {
    btn.textContent = THEME_ICONS[theme];
    btn.title = `当前主题：${THEME_NAMES[theme]}（点击切换）`;
  }
}
