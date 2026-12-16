import { act, cleanup, renderHook, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { useStore } from "./state";
import { useUrlParam } from "./useUrlParam";

describe("useUrlParam", () => {
  afterEach(cleanup);

  // Fails if a page that keeps its open object in the address still draws the one it had
  // after a row opens another, or after Back.
  it("reads the key again after a navigation and after Back", async () => {
    window.history.replaceState(null, "", "/admin/suites");
    const { result } = renderHook(() => useUrlParam("suite"));
    expect(result.current).toBeNull();

    act(() => useStore.getState().navigate("admin:suites", { query: { suite: "finance" } }));
    expect(result.current).toBe("finance");

    window.history.back();
    await waitFor(() => expect(result.current).toBeNull());
  });
});
