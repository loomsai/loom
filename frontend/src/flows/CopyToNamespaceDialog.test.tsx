import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { CopyToNamespaceDialog } from "./CopyToNamespaceDialog";

// A copy goes to another memory namespace you write: never a repository, a tracker or a
// collection.

const entry = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});

// The destinations come from the stored list_mine rows, as Propose to namespace's do.
const MINE = [
  entry("team"),
  entry("ops"),
  entry("docs", { role: "viewer" }),
  entry("col-r", { kind: "collection", title: "Research" }),
  entry("code-x", { kind: "code" }),
  entry("issues", { kind: "tracker" }),
];
const person: WhoAmI = { authenticated: true, subject: "o@example.com", org: "dev", roles: ["USER"], namespaces: [] };

beforeEach(() => {
  useStore.setState({
    whoami: person,
    myNamespaces: MINE,
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("CopyToNamespaceDialog", () => {
  // Fails when Copy offers what Propose to namespace does not: a namespace the person cannot
  // write, a collection, a repository, a tracker or the memory's own namespace.
  it("offers the namespaces Propose to namespace offers", async () => {
    render(
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="k"
        searchable
      />,
    );
    const select = await screen.findByLabelText(/Destination namespace/);
    await waitFor(() => expect(select).not.toHaveAttribute("data-disabled"));
    await userEvent.click(select);
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await within(options).findByText("ops · writer");
    expect([...options.querySelectorAll("[cui-select-item]")].map((o) => o.textContent)).toEqual(["ops · writer"]);
  });

  // Fails when the dialog does not say the copy skips review, or names no reviewed way.
  it("says the copy is live in the other namespace with no review", () => {
    render(
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="k"
        searchable
      />,
    );
    expect(screen.getByRole("dialog", { name: "Copy live to namespace" })).toHaveTextContent(
      "Copies k from team into another namespace, where it is live at once, with no review. " +
        "It is searchable there as soon as the copy is made, and it keeps a link back to its source; the original stays where it is. " +
        "For a review by an administrator of that namespace first, use Propose to namespace… instead.",
    );
  });

  // Fails when the dialog promises search for a copy no search returns: a 'high' one or an
  // episodic one has no search document, and neither has its copy.
  it("promises no search for a memory no search returns", () => {
    render(
      <CopyToNamespaceDialog
        open
        onOpenChange={() => {}}
        source={{ org: "dev", namespace: "team", agent: "loom-ui" }}
        memoryKey="k"
        searchable={false}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "Copy live to namespace" });
    expect(dialog).toHaveTextContent("No search returns it there, as none returns it here, and it keeps a link back");
    expect(dialog).not.toHaveTextContent("searchable");
  });
});
