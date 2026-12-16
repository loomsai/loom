import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { PropertiesPanel } from "./PropertiesPanel";

const open = () => userEvent.click(screen.getByRole("button", { name: /^Properties/ }));

describe("PropertiesPanel", () => {
  beforeEach(() => localStorage.clear());
  afterEach(cleanup);

  it("lists each property with its value, with no axe violation", async () => {
    const { container } = render(<PropertiesPanel properties={{ status: "accepted", owner: "dana" }} />);
    await open();
    expect(screen.getByRole("rowheader", { name: "status" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "accepted" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "dana" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a document without frontmatter properties has none", async () => {
    render(<PropertiesPanel properties={{}} />);
    await open();
    expect(screen.getByText("No frontmatter properties.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("shows no panel for a copy of a source, nor for a server that serves no properties", () => {
    const { container, rerender } = render(<PropertiesPanel properties={null} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<PropertiesPanel properties={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });
});
