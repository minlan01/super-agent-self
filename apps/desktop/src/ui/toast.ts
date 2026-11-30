/** Toast notifications — slide-in messages that auto-dismiss. */

export function showToast(
  message: string,
  type: "success" | "error" | "info" = "info",
  durationMs = 3000,
) {
  const container = document.querySelector<HTMLElement>(".toast-container");
  if (!container) return;

  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  const icons = { success: "✅", error: "❌", info: "ℹ️" };
  toast.innerHTML = `<span>${icons[type]}</span> <span>${escapeHtml(message)}</span>`;
  container.append(toast);

  setTimeout(() => {
    toast.classList.add("hide");
    setTimeout(() => toast.remove(), 300);
  }, durationMs);
}

function escapeHtml(value: string): string {
  return value.replace(/[&<>'"]/g, (char) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[char] ?? char,
  );
}
