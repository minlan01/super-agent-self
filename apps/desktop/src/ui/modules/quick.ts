/** Quick commands (E12: user-defined one-click prompts). */

import { $ } from "../state";
import { sendMessage } from "./send";

const QUICK_CMDS_KEY = "ss-quick-cmds";
const DEFAULT_QUICK_CMDS = [
  "把我刚才复制的内容整理成表格",
  "总结一下我们的对话要点",
  "看看我屏幕上是什么内容",
];

function loadQuickCmds(): string[] {
  try {
    const raw = localStorage.getItem(QUICK_CMDS_KEY);
    if (raw) {
      const arr = JSON.parse(raw);
      if (Array.isArray(arr) && arr.length) return arr.filter((x) => typeof x === "string");
    }
  } catch { /* fall through to defaults */ }
  return [...DEFAULT_QUICK_CMDS];
}

function saveQuickCmds(cmds: string[]) {
  try { localStorage.setItem(QUICK_CMDS_KEY, JSON.stringify(cmds)); } catch { /* ignore */ }
}

export function toggleQuickMenu(anchor: HTMLElement) {
  const existing = $("#quick-menu");
  if (existing) { existing.remove(); return; }
  const menu = document.createElement("div");
  menu.id = "quick-menu";
  menu.style.cssText =
    "position:fixed;z-index:999;background:var(--bg-1,#fff);border:1px solid var(--border,#ddd);" +
    "border-radius:10px;box-shadow:0 6px 24px rgba(0,0,0,.15);padding:6px;min-width:240px";
  const rect = anchor.getBoundingClientRect();
  menu.style.left = `${Math.max(8, rect.left - 200)}px`;
  menu.style.top = `${Math.min(window.innerHeight - 220, rect.bottom + 6)}px`;

  const render = () => {
    menu.innerHTML = "";
    for (const cmd of loadQuickCmds()) {
      const row = document.createElement("div");
      row.style.cssText = "display:flex;gap:6px;align-items:center;padding:6px 8px;border-radius:6px;cursor:pointer";
      row.onmouseenter = () => (row.style.background = "var(--bg-2,#f2f2f2)");
      row.onmouseleave = () => (row.style.background = "");
      const label = document.createElement("span");
      label.textContent = cmd;
      label.style.cssText = "flex:1;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap";
      label.title = cmd;
      const del = document.createElement("span");
      del.textContent = "✕";
      del.title = "删除";
      del.onclick = (e) => {
        e.stopPropagation();
        saveQuickCmds(loadQuickCmds().filter((c) => c !== cmd));
        render();
      };
      row.append(label, del);
      row.onclick = () => { menu.remove(); void sendMessage(cmd); };
      menu.append(row);
    }
    const add = document.createElement("div");
    add.textContent = "＋ 新增指令";
    add.style.cssText = "padding:6px 8px;font-size:13px;color:var(--accent,#4f6ef7);cursor:pointer;border-top:1px solid var(--border,#eee);margin-top:4px";
    add.onclick = () => {
      const val = window.prompt("输入快捷指令（发送给助手的完整指令）：");
      if (val && val.trim()) {
        const cmds = loadQuickCmds();
        cmds.push(val.trim());
        saveQuickCmds(cmds);
        render();
      }
    };
    menu.append(add);
  };
  render();
  document.body.append(menu);
  setTimeout(() => {
    const closer = (ev: MouseEvent) => {
      if (!menu.contains(ev.target as Node)) { menu.remove(); document.removeEventListener("click", closer); }
    };
    document.addEventListener("click", closer);
  }, 0);
}
