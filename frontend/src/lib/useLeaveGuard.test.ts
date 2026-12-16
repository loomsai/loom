import { act, renderHook } from "../test/rtl";
import { afterEach, expect, it, vi } from "vitest";
import { savePick, useStore } from "./state";
import { useLeaveGuard } from "./useLeaveGuard";

const posted: string[] = [];
afterEach(() => {
  vi.unstubAllGlobals();
  posted.length = 0;
  localStorage.clear();
  useStore.setState({ whoami: null, identity: null, linkOpened: null });
});

// A switch away from a page with unsent work asks first; the picker saves its pick before
// the answer. Staying saves the namespace the tab is on again (`savePick`: server-side for a
// platform admin only where list_mine has an active row for it), unless a link opened it:
// then the pick saved before the switch comes back.
it.each([
  ["a namespace its grant names", "PLATFORM_ADMIN", "joined", null, null, "joined", ["joined"]],
  ["a namespace only the role opens", "PLATFORM_ADMIN", "group-b", null, null, "group-b", []],
  ["a link's namespace, with an earlier pick", "PLATFORM_ADMIN", "group-b", "group-b", "joined", "joined", ["joined"]],
  ["a link's namespace, with no earlier pick", "PLATFORM_ADMIN", "group-b", "group-b", null, null, []],
  ["a link's namespace, without the role", "ADMIN", "group-b", "group-b", "joined", "joined", ["elsewhere", "joined"]],
])("staying on %s", async (_what, role, here, linkOpened, savedBefore, savedAfter, defaults) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("me/set-default-namespace")) posted.push(JSON.parse(String(init?.body)).namespace);
      const rows = [{ namespace: "joined", role: "writer", status: "active" }];
      return new Response(JSON.stringify({ rows }), { headers: { "Content-Type": "application/json" } });
    }),
  );
  if (savedBefore) localStorage.setItem("loom_namespace_v1", savedBefore);
  useStore.setState({
    whoami: { authenticated: true, subject: "ada", org: "dev", namespaces: [], roles: [role] },
    identity: { org: "dev", namespace: here, agent: "loom-ui" },
    linkOpened,
  });
  renderHook(() => useLeaveGuard(true, async () => false));
  await act(async () => {
    useStore.getState().setIdentity({ org: "dev", namespace: "elsewhere", agent: "loom-ui" });
    savePick("elsewhere");
    await new Promise((r) => setTimeout(r, 0));
  });
  expect(useStore.getState().identity?.namespace).toBe(here);
  expect([localStorage.getItem("loom_namespace_v1"), posted]).toEqual([savedAfter, defaults]);
});
