import { afterEach, describe, expect, it } from "vitest";
import { consumeWorkerConnectReturn, takeWorkerConnectReturn } from "./workerConnect";

describe("the values a worker profile's authorization server returns", () => {
  afterEach(() => {
    consumeWorkerConnectReturn();
    localStorage.clear();
    sessionStorage.clear();
    history.replaceState(null, "", "/");
  });

  // Fails when the code stays in the address (a later request's referrer and a reload
  // carry it), when it is kept anywhere a reload reads, or when it is handed out twice.
  it("the returned values are taken once and are in no browser store", () => {
    localStorage.clear();
    sessionStorage.clear();
    history.replaceState({ kept: 1 }, "", "/worker-connect/callback?state=st-1&code=code-proof&error=#frag");
    const cookies = document.cookie;
    takeWorkerConnectReturn();
    expect(window.location.pathname + window.location.search + window.location.hash).toBe("/worker-connect/callback");
    // The entry's own state is kept as it was, and holds none of the values.
    expect(history.state).toEqual({ kept: 1 });
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(document.cookie).toBe(cookies);
    // A second take, on the bare address, keeps what the first took.
    takeWorkerConnectReturn();
    expect(consumeWorkerConnectReturn()).toEqual({ state: "st-1", code: "code-proof", error: "" });
    expect(consumeWorkerConnectReturn()).toBeNull();
  });

  it("an error in the address is taken beside the state", () => {
    history.replaceState(null, "", "/worker-connect/callback/?error=access_denied&state=st-2");
    takeWorkerConnectReturn();
    expect(window.location.search).toBe("");
    expect(consumeWorkerConnectReturn()).toEqual({ state: "st-2", code: null, error: "access_denied" });
  });

  // Fails when a page that is not the callback loses its query, or its `code` is held.
  it("another path is left untouched", () => {
    history.replaceState(null, "", "/documents?state=st-3&code=not-a-return");
    takeWorkerConnectReturn();
    expect(window.location.pathname + window.location.search).toBe("/documents?state=st-3&code=not-a-return");
    expect(consumeWorkerConnectReturn()).toBeNull();
  });
});
