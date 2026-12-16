import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { ReplacedByBadge } from "./ReplacedByBadge";

describe("ReplacedByBadge", () => {
  afterEach(cleanup);

  it("names the replacing document and opens it, with no axe violation", async () => {
    const onOpen = vi.fn();
    const { container } = render(
      <ReplacedByBadge
        replacedBy={{ readable: true, namespace: "team", source_uri: "adr/12.md", title: "ADR 12" }}
        pageNs="team"
        onOpen={onOpen}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Replaced by ADR 12" }));
    expect(onOpen).toHaveBeenCalledWith("adr/12.md", "team");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names nothing of a replacing document the caller cannot read", () => {
    render(<ReplacedByBadge replacedBy={{ readable: false }} pageNs="team" onOpen={vi.fn()} />);
    expect(screen.getByText("Replaced by a document you can't read")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows nothing for a document nothing replaces", () => {
    const { container } = render(<ReplacedByBadge replacedBy={null} pageNs="team" onOpen={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
  });
});
