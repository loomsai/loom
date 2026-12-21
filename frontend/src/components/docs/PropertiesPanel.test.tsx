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

  it("shows no panel for a document without properties, a copy of a source, nor for a server that serves none", () => {
    const { container, rerender } = render(<PropertiesPanel properties={{}} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<PropertiesPanel properties={null} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<PropertiesPanel properties={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });
});
