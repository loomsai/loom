import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import { CodeView } from "../views/Code";
import { OpenPrDialog, PR_NUMBER_PROBLEM } from "./OpenPrDialog";

// Go to PR asks for a number and hands it on; the review brief drawer answers what there is
// of that PR, so the dialog words no state of its own.

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

describe("the Go to PR dialog", () => {
  it("refuses 0 and text, and hands on a whole number", async () => {
    const user = userEvent.setup();
    const onShow = vi.fn();
    render(<OpenPrDialog onShow={onShow} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "Show a pull request's brief" });
    const field = within(dialog).getByLabelText("PR number");

    await user.type(field, "0");
    await user.click(within(dialog).getByRole("button", { name: "Show brief" }));
    expect(within(dialog).getByText(PR_NUMBER_PROBLEM)).toBeInTheDocument();
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(onShow).not.toHaveBeenCalled();

    await user.clear(field);
    await user.click(within(dialog).getByRole("button", { name: "Show brief" }));
    expect(onShow).not.toHaveBeenCalled();

    await user.clear(field);
    await user.type(field, "830{Enter}");
    expect(onShow).toHaveBeenCalledWith(830);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  describe("on a repository", () => {
    beforeEach(() => {
      invalidateShared();
      useStore.setState({
        authed: true,
        identity: { org: "dev", namespace: "default", agent: "loom-ui" },
        view: "code",
      });
      stubCodeFetch(() => [codeRepoFixture], {
        "/v1/code.index_status": null,
        "/v1/code.review_brief": {
          verdict: "ok",
          verdict_causes: [],
          pr_number: 830,
          merge_sha: "abc",
          source: "precomputed",
          sections: { symbols: { steps: [] } },
          runs: [],
        },
      });
    });

    it("sets ?pr= and opens the brief drawer, which closing drops", async () => {
      const user = userEvent.setup();
      window.history.replaceState(null, "", "/repositories?repo=code-app");
      render(<CodeView />);
      await user.click(await screen.findByRole("button", { name: "Go to PR" }));
      const dialog = await screen.findByRole("dialog", { name: "Show a pull request's brief" });
      await user.type(within(dialog).getByLabelText("PR number"), "830");
      await user.click(within(dialog).getByRole("button", { name: "Show brief" }));
      await waitFor(() => expect(window.location.search).toBe("?repo=code-app&pr=830"));
      const drawer = await screen.findByRole("dialog", { name: "PR #830" });
      expect(await within(drawer).findByText("Merged")).toBeInTheDocument();
      await user.click(within(drawer).getByRole("button", { name: "Close" }));
      await waitFor(() => expect(window.location.search).toBe("?repo=code-app"));
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("opens the brief the address names", async () => {
      window.history.replaceState(null, "", "/repositories?repo=code-app&pr=830");
      render(<CodeView />);
      expect(await screen.findByRole("dialog", { name: "PR #830" })).toBeInTheDocument();
    });
  });
});
