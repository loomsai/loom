import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../test/axe";
import { renderAsRoles } from "../test/renderAsRoles";
import { cleanup, render, screen } from "../test/rtl";
import { CATALOGUE_EMPTY, LIVE_EMPTY, SourcesTabs } from "./SourcesTabs";

const LIST = <p>The namespace's sources</p>;
const tabNames = () => screen.getAllByRole("tab").map((t) => t.textContent);

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

describe("the Sources panel's tabs", () => {
  // Fails when a role is not shown a tab, the Catalogue tab among them for a viewer.
  it("every role sees Sources, Catalogue and Live, on Sources", async () => {
    history.replaceState(null, "", "/library?sources=open");
    await renderAsRoles(
      () => <SourcesTabs list={LIST} />,
      ["viewer", "writer", "admin"],
      (role, view) => {
        expect(tabNames(), role).toEqual(["Sources", "Catalogue", "Live"]);
        expect(view.getByRole("tablist", { name: "Document sources" })).toBeInTheDocument();
        expect(view.getByRole("tab", { name: "Sources" })).toHaveAttribute("aria-selected", "true");
        expect(view.getByText("The namespace's sources")).toBeInTheDocument();
      },
    );
  });

  // Fails when the address does not open its tab, or a value this build does not know
  // opens anything but Sources.
  it.each([
    ["catalogue", "Catalogue", CATALOGUE_EMPTY],
    ["live", "Live", LIVE_EMPTY],
    ["cards", "Sources", "The namespace's sources"],
  ])("opens the tab the address names: %s", async (value, tab, text) => {
    history.replaceState(null, "", `/library?sources=open&sources_tab=${value}`);
    // In a landmark, as the Library draws it.
    const { baseElement } = render(
      <main>
        <SourcesTabs list={LIST} />
      </main>,
    );
    expect(screen.getByRole("tab", { name: tab })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when a tab is not written to the address, Sources leaves a key behind, or
  // Catalogue and Live make a request.
  it("writes the open tab to the address and reads nothing", async () => {
    const fetched = vi.fn();
    vi.stubGlobal("fetch", fetched);
    history.replaceState(null, "", "/library?namespace=team&sources=open");
    const user = userEvent.setup();
    render(<SourcesTabs list={LIST} />);
    await user.click(screen.getByRole("tab", { name: "Catalogue" }));
    expect(window.location.search).toBe("?namespace=team&sources=open&sources_tab=catalogue");
    expect(screen.getByText(CATALOGUE_EMPTY)).toBeInTheDocument();
    // The arrow keys move between tabs and open each.
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("tab", { name: "Live" })).toHaveFocus();
    expect(screen.getByText(LIVE_EMPTY)).toBeInTheDocument();
    expect(window.location.search).toBe("?namespace=team&sources=open&sources_tab=live");
    await user.click(screen.getByRole("tab", { name: "Sources" }));
    expect(window.location.search).toBe("?namespace=team&sources=open");
    expect(screen.getByText("The namespace's sources")).toBeInTheDocument();
    expect(fetched).not.toHaveBeenCalled();
  });
});
