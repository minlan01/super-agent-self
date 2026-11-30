/** Shared string/formatting helpers. */

export function escapeHtml(value: string): string {
  return value.replace(/[&<>'"]/g, (c) =>
    (
      {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        "'": "&#39;",
        '"': "&quot;",
      } as Record<string, string>
    )[c] ?? c,
  );
}
