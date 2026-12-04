import { describe, expect, it } from "vitest";

import { escapeHtml } from "./util";

describe("escapeHtml", () => {
  it("escapes angle brackets", () => {
    expect(escapeHtml("<script>")).toBe("&lt;script&gt;");
  });

  it("escapes ampersand", () => {
    expect(escapeHtml("a & b")).toBe("a &amp; b");
  });

  it("escapes double quotes", () => {
    expect(escapeHtml('"')).toBe("&quot;");
  });

  it("escapes single quotes", () => {
    expect(escapeHtml("'")).toBe("&#39;");
  });

  it("leaves empty string unchanged", () => {
    expect(escapeHtml("")).toBe("");
  });

  it("leaves plain text unchanged", () => {
    expect(escapeHtml("hello world 123")).toBe("hello world 123");
  });
});
