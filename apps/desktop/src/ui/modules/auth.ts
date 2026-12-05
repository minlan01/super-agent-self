/** Sidecar health indicator + login/register flow + entering the app. */

import { setToken, sidecarRequest, getSidecarStatus } from "../api";
import type { CurrentUser } from "../types";
import { showToast } from "../toast";
import { $, state } from "../state";
import { initWelcome } from "./welcome";
import { loadRecentConversation, loadTaskHistory } from "./history";
import { refreshBadges } from "./notifications";
import { loadScheduledList } from "./schedule";
import { initSSE } from "./sse";

// ── Sidecar ──────────────────────────────────────────────────────

export async function refreshSidecar() {
  const dot = $("#auth-sidecar-dot");
  const text = $("#auth-sidecar-text");
  try {
    const status = await getSidecarStatus();
    if (!status.running || !status.healthy) {
      dot?.classList.add("error");
      if (text) text.textContent = "本地服务未运行";
      return;
    }
    const health = await sidecarRequest<{ version: string; api_ready?: boolean }>(
      "GET",
      "/health",
    );
    if (health.api_ready === false) {
      dot?.classList.add("warn");
      if (text) text.textContent = "正在启动...";
      setTimeout(() => void refreshSidecar(), 1000);
      return;
    }
    dot?.classList.add("ok");
    if (text) text.textContent = `已连接 v${health.version}`;
  } catch {
    dot?.classList.add("error");
    if (text) text.textContent = "连接失败";
  }
}

// ── Auth ─────────────────────────────────────────────────────────

export async function login(username: string, password: string) {
  const resp = await sidecarRequest<{
    data: { token: string; user: CurrentUser };
  }>("POST", "/api/v1/auth/login", { username, password });
  state.authToken = resp.data.token;
  setToken(resp.data.token);
  state.currentUser = resp.data.user;
  enterApp(resp.data.user);
}

export async function register(username: string, password: string) {
  if (password.length < 8) {
    showToast("密码至少 8 个字符", "error");
    return;
  }
  await sidecarRequest("POST", "/api/v1/auth/register", {
    username,
    password,
  });
  showToast("账户创建成功", "success");
  await login(username, password);
}

export function enterApp(user: CurrentUser) {
  $("#auth-overlay")!.classList.add("hidden");
  $("#app-shell")!.classList.remove("hidden");

  const avatar = $("#user-avatar")!;
  avatar.textContent = user.username[0]?.toUpperCase() ?? "?";
  $("#user-name")!.textContent = user.username;
  $("#user-role")!.textContent = user.role;

  initWelcome();
  initSSE(user.id); // Start real-time kernel event stream
  void loadTaskHistory();
  void refreshBadges();
  void sidecarRequest("GET", "/api/v1/system/heartbeat").catch(() => {}); // G3: ping on login to activate (it only starts when queried)
  void loadScheduledList(); // G4: refresh scheduled tasks on login
  void loadRecentConversation(user.id); // G7: restore last conversation
}

export function logout() {
  setToken(null);
  state.authToken = null;
  state.currentUser = null;
  $("#app-shell")!.classList.add("hidden");
  $("#auth-overlay")!.classList.remove("hidden");
}
