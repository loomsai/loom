import { cleanup, fireEvent, render, screen } from "../../test/rtl";
import { useState } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { axeViolations } from "../../test/axe";
import { checkNote, NoteField } from "./NoteField";

// The note field the save, the import, the fork and the archive share: what names and
// describes it, and which notes its check lets a dialog send.

const HELPER = "What the fork is for.";

function Field() {
  const [note, setNote] = useState("");
  return <NoteField id="skill-test-note" value={note} onChange={setNote} helper={HELPER} busy={false} />;
}

describe("The skill note field", () => {
  afterEach(cleanup);

  // Fails if the field is not named, if its helper is not its description, or if a note
  // over the bound is cut on paste, is not marked invalid, or loses the helper to the error.
  it("ties the helper and the error to the field", async () => {
    const { container } = render(<Field />);
    const field = screen.getByRole("textbox", { name: "Note (optional)" });
    expect(field).toHaveAccessibleDescription(HELPER);
    expect(field).not.toHaveAttribute("aria-invalid");
    expect(field).not.toHaveAttribute("maxlength");
    expect(await axeViolations(container)).toEqual([]);

    fireEvent.change(field, { target: { value: "a".repeat(501) } });
    expect((field as HTMLTextAreaElement).value).toHaveLength(501);
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(`At most 500 characters. ${HELPER}`);
    expect(await axeViolations(container)).toEqual([]);

    fireEvent.change(field, { target: { value: "a".repeat(500) } });
    expect(field).not.toHaveAttribute("aria-invalid");
    expect(field).toHaveAccessibleDescription(HELPER);
  });

  // Fails if a character outside the basic plane counts twice (a note the server takes
  // would be refused here), if the spaces around a note count, or if 501 characters pass.
  it("counts characters as the server does, after trimming", () => {
    expect(checkNote("\u{1F600}".repeat(500))).toEqual({ note: "\u{1F600}".repeat(500), reason: null });
    expect(checkNote(`  ${"a".repeat(500)}\n `)).toEqual({ note: "a".repeat(500), reason: null });
    expect(checkNote("a".repeat(501)).reason).toBe("The note is over 500 characters.");
    expect(checkNote("\u{1F600}".repeat(501)).reason).toBe("The note is over 500 characters.");
    expect(checkNote("   ")).toEqual({ note: "", reason: null });
  });
});
