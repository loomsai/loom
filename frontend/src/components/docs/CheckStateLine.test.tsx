import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { CheckStateLine } from "./CheckStateLine";
import { check } from "./fixtures";

describe("CheckStateLine", () => {
  afterEach(cleanup);

  it("prints each check's note as served, with no axe violation", async () => {
    const checks = [
      check(),
      check({ repo: "r-2", state: "behind", note: "acme/web: 3 commits behind main." }),
      check({ repo: "r-3", note: "" }),
    ];
    const { container } = render(<CheckStateLine checks={checks} />);
    expect(screen.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "acme/api: checked at 0123456789ab.",
      "acme/web: 3 commits behind main.",
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("offers Turn on repository documents only where the repository has them off and the person may", async () => {
    const turnOn = vi.fn();
    const checks = [
      check({ state: "not_checked", documents_off: true, note: "acme/api: repository documents are off." }),
      check({
        repo: "r-2",
        state: "not_checked",
        documents_off: true,
        note: "acme/web: repository documents are off.",
      }),
    ];
    render(<CheckStateLine checks={checks} enable={(c) => (c.repo === "r-1" ? turnOn : null)} />);
    const buttons = screen.getAllByRole("button", { name: "Turn on repository documents" });
    expect(buttons).toHaveLength(1);
    await userEvent.click(buttons[0]);
    expect(turnOn).toHaveBeenCalled();
  });

  it("draws nothing with no note to print", () => {
    const { container } = render(<CheckStateLine checks={[check({ note: "" })]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
