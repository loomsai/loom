import { render, screen } from "../test/rtl";
import { describe, expect, it, vi } from "vitest";
import { SubjectHelp } from "./SubjectHelp";

const auth = vi.hoisted(() => ({ off: false }));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  isAuthDisabled: () => auth.off,
}));

// The add field's help says what a person's handle or email gets on this server.
describe("SubjectHelp", () => {
  it("offers an invitation link for an email where sign-in is on", () => {
    auth.off = false;
    render(<SubjectHelp id="h" />);
    expect(screen.getByText(/any other email gets an invitation link/)).toBeInTheDocument();
  });

  it("says a person nothing holds is granted as typed where sign-in is off", () => {
    auth.off = true;
    render(<SubjectHelp id="h" />);
    expect(
      screen.getByText(/granted under its stored spelling, .* and any other handle or email as typed/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/invitation link/)).toBeNull();
  });
});
