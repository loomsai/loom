import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listMine, registerNamespace } from "../api";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { CreateNamespaceDialog } from "./CreateNamespaceDialog";

// A create from any page drops the shared list_mine read: the picker and Namespaces in your
// org then read the new admin grant, instead of a cached list without the namespace.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, registerNamespace: vi.fn(async () => ({})), listMine: vi.fn(async () => []) };
});

beforeEach(() => {
  invalidateShared();
  vi.mocked(listMine).mockClear();
  useStore.setState({
    whoami: { authenticated: true, subject: "pat", org: "dev", roles: ["WRITER"] },
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
  });
});
afterEach(() => cleanup());

describe("CreateNamespaceDialog", () => {
  it("switches to the new namespace and drops the shared list_mine read", async () => {
    await sharedMine("dev");
    expect(listMine).toHaveBeenCalledTimes(1);
    const user = userEvent.setup();
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    await user.type(screen.getByRole("textbox", { name: /^Name/ }), "fresh-ns");
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("fresh-ns"));
    expect(registerNamespace).toHaveBeenCalledTimes(1);
    await sharedMine("dev");
    expect(listMine).toHaveBeenCalledTimes(2);
  });
});
