import { describe, expect, it } from "vitest";
import { isEditableTarget } from "./sidebar-collapse";

describe("isEditableTarget", () => {
  it("flags input, textarea and contenteditable targets", () => {
    expect(isEditableTarget({ tagName: "INPUT" } as HTMLElement)).toBe(true);
    expect(isEditableTarget({ tagName: "TEXTAREA" } as HTMLElement)).toBe(true);
    expect(
      isEditableTarget({
        tagName: "DIV",
        isContentEditable: true,
      } as unknown as HTMLElement),
    ).toBe(true);
  });

  it("ignores non-editable targets and null", () => {
    expect(isEditableTarget({ tagName: "DIV" } as HTMLElement)).toBe(false);
    expect(isEditableTarget(null)).toBe(false);
  });
});
