import { act, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProblemsBanner, useProblemsNoticeShows } from "./ProblemsBanner";
import type { WhoAmI } from "../api";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";

// A fresh Response per call: a body stream reads once.
const health = (body: unknown) => vi.fn(async () => new Response(JSON.stringify(body)));

const fakeLlm = { code: "fake_llm", severity: "warn", message: "The LLM is fake.", fix: "Set it." };
// The body of a 503: ClickHouse did not answer the ping.
const down = {
  status: "degraded",
  ch_ok: false,
  problems: [
    {
      code: "clickhouse_unreachable",
      severity: "error",
      message: "ClickHouse did not answer this server's ping (OperationalError).",
      fix: "Check LOOM_CH_HOST.",
    },
    fakeLlm,
  ],
};

const member = (roles: string[]): WhoAmI => ({
  authenticated: true,
  subject: "erin@example.com",
  org: "me",
  roles,
  namespaces: ["team"],
});

describe("ProblemsBanner", () => {
  beforeEach(() => {
    sessionStorage.clear();
    invalidateShared(); // the health read is memoised across askers
    // The one user of a server with auth off applies the fixes, as a platform admin does.
    useStore.setState({ whoami: { authenticated: false } });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
    useStore.setState({ whoami: null });
  });

  // Fails when someone who cannot apply a fix is shown the deployment's problems: the
  // fixes name settings and environment variables only a platform admin changes.
  it.each([["VIEWER"], ["WRITER"], ["ORG_ADMIN"]])("shows a %s no warnings", async (role) => {
    useStore.setState({ whoami: member([role]) });
    vi.stubGlobal("fetch", health({ status: "ok", problems: [fakeLlm] }));
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.queryByTestId("problems-banner")).not.toBeInTheDocument();
  });

  it("tells a member only that Loom is degraded, with no problem or fix", async () => {
    useStore.setState({ whoami: member(["WRITER"]) });
    vi.stubGlobal("fetch", health(down));
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.getByTestId("problems-banner")).toHaveTextContent(
      "Loom is degraded. Some requests may fail until its operator fixes it.",
    );
    expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
    expect(screen.queryByText(/LOOM_CH_HOST/)).not.toBeInTheDocument();
  });

  it("shows a platform admin every problem with its fix", async () => {
    useStore.setState({ whoami: member(["PLATFORM_ADMIN"]) });
    vi.stubGlobal("fetch", health({ status: "ok", problems: [fakeLlm] }));
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.getByText(/Loom is running with warnings — 1 problem/)).toBeInTheDocument();
    expect(screen.getByText("Set it.")).toBeInTheDocument();
  });

  it("shows nothing before whoami answers", async () => {
    useStore.setState({ whoami: null });
    vi.stubGlobal("fetch", health(down));
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.queryByTestId("problems-banner")).not.toBeInTheDocument();
  });

  // Fails when an outage the page loaded during stays on screen after ClickHouse answers
  // again, or when the banner keeps reading health once it has: it reads once a minute
  // while it says degraded, and only then.
  it("leads a ClickHouse outage's 503 with it, and clears once health answers again", async () => {
    vi.useFakeTimers();
    const fetch = vi.fn(async () => new Response(JSON.stringify({ status: "ok", problems: [] })));
    fetch.mockImplementationOnce(async () => new Response(JSON.stringify(down), { status: 503 }));
    vi.stubGlobal("fetch", fetch);
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.getByText(/Loom is degraded — 2 problems/)).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")[0]).toHaveTextContent("ClickHouse did not answer");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(screen.queryByTestId("problems-banner")).not.toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  // Fails when the poll runs where nothing armed it: a degraded banner the reader
  // dismissed, or an answer that is not degraded.
  it("reads health once when the degraded banner is dismissed, or the status is ok", async () => {
    vi.useFakeTimers();
    const outage = vi.fn(async () => new Response(JSON.stringify(down), { status: 503 }));
    vi.stubGlobal("fetch", outage);
    const first = await act(async () => render(<ProblemsBanner />));
    fireEvent.click(screen.getByRole("button", { name: /Dismiss for this session/ }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(outage).toHaveBeenCalledTimes(1);
    first.unmount();

    sessionStorage.clear();
    invalidateShared();
    const ok = health({ status: "ok", problems: [fakeLlm] });
    vi.stubGlobal("fetch", ok);
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.getByText(/Loom is running with warnings — 1 problem/)).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(ok).toHaveBeenCalledTimes(1);
  });

  it("renders each warn/error problem with its fix, errors first, and hides info", async () => {
    vi.stubGlobal(
      "fetch",
      health({
        status: "degraded",
        problems: [
          { code: "workers_lease_absent", severity: "info", message: "no lease", fix: "Run the workers service." },
          {
            code: "fake_llm",
            severity: "warn",
            message: "The LLM is the fake echo client.",
            fix: "Set LOOM_LLM_PROVIDER=openai with OPENAI_API_KEY.",
          },
          {
            code: "embedding_dim_mismatch",
            severity: "error",
            message: "1536-dim vs LOOM_EMBEDDING_DIM=1024.",
            fix: "Set LOOM_EMBEDDING_DIM=1536.",
          },
        ],
      }),
    );
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.getByText(/Loom is degraded/)).toBeInTheDocument();
    const items = screen.getAllByRole("listitem");
    expect(items.map((li) => li.getAttribute("data-severity"))).toEqual(["error", "warn"]);
    expect(screen.getByText("Set LOOM_EMBEDDING_DIM=1536.")).toBeInTheDocument();
    expect(screen.getByText("Set LOOM_LLM_PROVIDER=openai with OPENAI_API_KEY.")).toBeInTheDocument();
    expect(screen.queryByText("no lease")).not.toBeInTheDocument();
  });

  it("heads with the deployment's status: a failing code-index tier at error is not degraded", async () => {
    vi.stubGlobal(
      "fetch",
      health({
        status: "ok",
        problems: [
          {
            code: "code_tier_failing",
            severity: "error",
            message: "1 code-index tier is failing.",
            fix: "Set the token.",
          },
        ],
      }),
    );
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.getByText(/Loom is running with warnings — 1 problem/)).toBeInTheDocument();
    expect(screen.getByRole("listitem").getAttribute("data-severity")).toBe("error");
  });

  it("folds a warning's problems under its headline, and opens a degraded deployment's", async () => {
    const one = [{ code: "fake_llm", severity: "warn", message: "The LLM is fake.", fix: "Set it." }];
    vi.stubGlobal("fetch", health({ status: "ok", problems: one }));
    const { container, unmount } = await act(async () => render(<ProblemsBanner />));
    const fold = container.querySelector("details");
    expect(fold?.open).toBe(false);
    // The headline opens it, and its marker is Click UI's chevron, not the browser's.
    const summary = container.querySelector("summary") as HTMLElement;
    expect(summary).toHaveClass("details-summary");
    expect(summary.querySelector(".details-chevron svg")).not.toBeNull();
    await act(async () => summary.click());
    expect(fold?.open).toBe(true);
    unmount();
    invalidateShared();
    vi.stubGlobal("fetch", health({ status: "degraded", problems: one }));
    const again = await act(async () => render(<ProblemsBanner />));
    expect(again.container.querySelector("details")?.open).toBe(true);
  });

  it("out-of-date checks raise no banner", async () => {
    vi.stubGlobal(
      "fetch",
      health({
        status: "ok",
        problems: [
          {
            code: "out_of_date_checks_pr_history_off",
            severity: "info",
            message:
              "unavailable: out-of-date checks — 2 repositories whose memories name a PR or issue: PR history is off",
            fix: "the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true",
          },
          {
            code: "out_of_date_checks_no_github_token",
            severity: "info",
            message: "partial: out-of-date checks — 1 repository whose memories name a PR or issue: no GitHub token",
            fix: "the Loom operator sets LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)",
          },
        ],
      }),
    );
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.queryByTestId("problems-banner")).not.toBeInTheDocument();
  });

  it("renders nothing when the server reports no problems", async () => {
    vi.stubGlobal("fetch", health({ status: "ok", problems: [] }));
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.queryByTestId("problems-banner")).not.toBeInTheDocument();
  });

  it("renders nothing, and does not throw, when problems is not a list", async () => {
    vi.stubGlobal("fetch", health({ status: "degraded", problems: "x" }));
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.queryByTestId("problems-banner")).not.toBeInTheDocument();
  });

  it("drops malformed entries and keeps the well-formed ones", async () => {
    vi.stubGlobal(
      "fetch",
      health({
        problems: [
          null,
          "fake_llm",
          { code: "no_fix", severity: "error", message: "no fix sentence" },
          { code: "fake_llm", severity: "warn", message: "fake", fix: "Set LOOM_LLM_PROVIDER=openai." },
        ],
      }),
    );
    await act(async () => {
      render(<ProblemsBanner />);
    });
    expect(screen.getByText(/Loom is running with warnings — 1 problem/)).toBeInTheDocument();
    expect(screen.queryByText("no fix sentence")).not.toBeInTheDocument();
  });

  it("is dismissible for the session", async () => {
    vi.stubGlobal(
      "fetch",
      health({
        problems: [{ code: "fake_llm", severity: "warn", message: "fake", fix: "Set LOOM_LLM_PROVIDER=openai." }],
      }),
    );
    await act(async () => {
      render(<ProblemsBanner />);
    });
    fireEvent.click(screen.getByRole("button", { name: /Dismiss for this session/ }));
    expect(screen.queryByTestId("problems-banner")).not.toBeInTheDocument();
    expect(sessionStorage.getItem("loom_problems_banner_v1_dismissed")).toBe("1");
  });

  // Fails when a page is told the notice draws a problem it does not: before the answer,
  // of an `info` entry, once dismissed, or once the banner is gone.
  it("says which problems the notice draws, and none once it is dismissed or gone", async () => {
    let answer: (r: Response) => void = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (answer = resolve))),
    );
    function Probe() {
      const warn = useProblemsNoticeShows("fake_llm");
      const info = useProblemsNoticeShows("workers_lease_absent");
      return <output data-testid="probe">{`${warn} ${info}`}</output>;
    }
    function Page({ banner }: { banner: boolean }) {
      return (
        <>
          {banner && <ProblemsBanner />}
          <Probe />
        </>
      );
    }
    const { rerender } = render(<Page banner />);
    const probe = () => screen.getByTestId("probe").textContent;
    expect(probe()).toBe("false false");
    await act(async () =>
      answer(
        new Response(
          JSON.stringify({
            status: "ok",
            problems: [
              { code: "fake_llm", severity: "warn", message: "The LLM is fake.", fix: "Set it." },
              { code: "workers_lease_absent", severity: "info", message: "no lease", fix: "Run the workers." },
            ],
          }),
        ),
      ),
    );
    await waitFor(() => expect(probe()).toBe("true false"));
    fireEvent.click(screen.getByRole("button", { name: /Dismiss for this session/ }));
    expect(probe()).toBe("false false");

    // A banner that draws the problem again, then leaves the page.
    sessionStorage.clear();
    invalidateShared();
    vi.stubGlobal(
      "fetch",
      health({ problems: [{ code: "fake_llm", severity: "warn", message: "The LLM is fake.", fix: "Set it." }] }),
    );
    rerender(<Page banner={false} />);
    rerender(<Page banner />);
    await waitFor(() => expect(probe()).toBe("true false"));
    rerender(<Page banner={false} />);
    expect(probe()).toBe("false false");
  });
});
