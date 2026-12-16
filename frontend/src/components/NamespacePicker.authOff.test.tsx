import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { NamespacePicker } from "./NamespacePicker";

// With auth off the header holds the same picker a signed-in person gets, over the
// namespaces list_mine grants the single user. A pick stays in this browser: it never
// becomes the server-side default that agent calls naming no namespace land in. One person
// uses the server, so the panel offers nothing to join and no one to invite.

const row = (namespace: string, extra: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...extra,
});
const MINE = [row("local"), row("my-app")];

// The boot snippet's flag, set before api.ts reads it, so its own calls see auth off too.
vi.hoisted(() => {
  window.__LOOM_AUTH_DISABLED = true;
});
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => MINE),
}));

// As authOffWhoami answers: the server's /v1/whoami with no token says not authenticated.
const whoami: WhoAmI = {
  authenticated: false,
  subject: "you",
  org: "acme",
  namespaces: ["local"],
  roles: ["PLATFORM_ADMIN"],
  is_service_account: false,
};

describe("NamespacePicker with auth off", () => {
  const paths: string[] = [];
  beforeEach(() => {
    invalidateShared();
    localStorage.clear();
    paths.length = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        paths.push(new URL(url, "http://localhost").pathname);
        return new Response("{}", { status: 200 });
      }),
    );
    useStore.setState({
      authed: true,
      whoami,
      myNamespaces: MINE,
      identity: { org: "acme", namespace: "local", agent: "loom-ui" },
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  async function openPicker() {
    render(<NamespacePicker />);
    fireEvent.click(screen.getByRole("button", { name: "Namespace: local" }));
    const dialog = await screen.findByRole("dialog", { name: "Namespaces" });
    await within(dialog).findByRole("textbox", { name: "Search namespaces" });
    return dialog;
  }

  it("switches to another of the single user's namespaces and keeps the pick in this browser", async () => {
    const dialog = await openPicker();
    fireEvent.click(within(dialog).getByRole("button", { name: /my-app/ }));
    expect(useStore.getState().identity?.namespace).toBe("my-app");
    expect(localStorage.getItem("loom_namespace_v1")).toBe("my-app");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Namespaces" })).toBeNull());
    expect(paths).not.toContain("/v1/me/set-default-namespace");
  });

  it("offers creating a namespace, and nothing to join and no one to invite", async () => {
    const dialog = await openPicker();
    expect(within(dialog).getByRole("button", { name: "Create namespace" })).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: /Find public namespaces/ })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: /Invite people/ })).toBeNull();
  });
});
