import { useEffect, useState } from "react";
import { create } from "zustand";
import type { WhoAmI } from "../api";
import { useVisiblePoll } from "../lib/hooks";
import { hasPlatformAdminClaim } from "../lib/role";
import { sharedHealth } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { Alert } from "./ui/Alert";
import { Summary } from "./ui/Summary";
import { Badge } from "@clickhouse/click-ui/Badge";
import { IconButton } from "./IconButton";

const STORAGE_KEY = "loom_problems_banner_v1_dismissed";

interface HealthProblem {
  code: string;
  severity: "info" | "warn" | "error";
  message: string;
  fix: string;
  source?: string;
}

/** The well-formed entries of a `/v1/health` body's `problems`; [] when it is absent or
 *  not a list (a proxy's rewrite) — a bad body means no banner, never a
 *  render crash. */
export function healthProblems(d: Record<string, unknown>): HealthProblem[] {
  const raw: unknown = d.problems;
  if (!Array.isArray(raw)) return [];
  return raw.filter(isHealthProblem);
}

function isHealthProblem(p: unknown): p is HealthProblem {
  return (
    typeof p === "object" &&
    p !== null &&
    "code" in p &&
    typeof p.code === "string" &&
    "severity" in p &&
    (p.severity === "info" || p.severity === "warn" || p.severity === "error") &&
    "message" in p &&
    typeof p.message === "string" &&
    "fix" in p &&
    typeof p.fix === "string" &&
    (!("source" in p) || p.source === undefined || typeof p.source === "string")
  );
}

/** The warn and error entries, errors first — the ones worth a banner. */
function visibleProblems(all: HealthProblem[]): HealthProblem[] {
  const rank = { error: 0, warn: 1, info: 2 };
  return all
    .filter((p) => p.severity === "error" || p.severity === "warn")
    .sort((a, b) => rank[a.severity] - rank[b.severity]);
}

/** Who applies the fixes: a platform admin, or the one user of a server with auth off. They
 *  name settings and environment variables nobody else can change. */
function runsDeployment(whoami: WhoAmI | null): boolean {
  return !!whoami && (!whoami.authenticated || hasPlatformAdminClaim(whoami));
}

const OUTAGE_LINE = "Loom is degraded. Some requests may fail until its operator fixes it.";

/** The codes of the problems the banner draws now: none before its answer, once it is
 *  dismissed and once it is unmounted. */
const useDrawnCodes = create<{ codes: readonly string[] }>(() => ({ codes: [] }));

/** Whether the banner draws a problem of that code now. A page that points at the banner
 *  for one problem asks here: the banner reads health again only while it says degraded and
 *  can be dismissed, so it may not list what the page's own read finds. */
export function useProblemsNoticeShows(code: string): boolean {
  return useDrawnCodes((s) => s.codes.includes(code));
}

/**
 * ProblemsBanner — the `problems` list `/v1/health` carries, rendered on every view for
 * whoever runs the deployment (`runsDeployment`): one line per warn/error problem, each
 * with the fix sentence the server attached (an env var or a command). The list folds
 * under the headline, which opens it; a degraded deployment's list starts open, so a
 * warning marks every page without filling its top. Anyone else sees only that Loom is
 * degraded, while it is. Dismissible for the browser session.
 */
export function ProblemsBanner() {
  const whoami = useStore((s) => s.whoami);
  const operator = runsDeployment(whoami);
  const [reported, setReported] = useState<HealthProblem[] | null>(null);
  // The headline is the deployment's `status`: a problem about the data it holds (a
  // repository's failing code-index tier) can be an error without degrading it.
  const [degraded, setDegraded] = useState(false);
  const [dismissed, setDismissed] = useState(false);

  const read = () => {
    sharedHealth()
      .then((d) => {
        if (d) {
          setReported(healthProblems(d));
          setDegraded(d.status === "degraded");
        }
      })
      .catch(() => {
        /* swallow; banner is best-effort */
      });
  };
  useEffect(() => {
    try {
      if (sessionStorage.getItem(STORAGE_KEY) === "1") {
        setDismissed(true);
        return;
      }
    } catch {
      /* */
    }
    read();
  }, []);
  // A degraded answer is read again each minute, so an outage the page loaded during
  // clears once it ends.
  useVisiblePoll(read, 60_000, degraded && !dismissed);

  const problems = dismissed || !reported || !operator ? [] : visibleProblems(reported);
  // Someone who cannot apply the fixes learns only that requests may fail.
  const outage = !operator && !!whoami && degraded && !dismissed;
  // The codes drawn, as one string: the effect runs when they change, not at each render.
  const drawn = problems.map((p) => p.code).join("\n");
  useEffect(() => {
    useDrawnCodes.setState({ codes: drawn ? drawn.split("\n") : [] });
    return () => useDrawnCodes.setState({ codes: [] });
  }, [drawn]);

  if (problems.length === 0 && !outage) return null;

  const dismiss = () => {
    try {
      sessionStorage.setItem(STORAGE_KEY, "1");
    } catch {
      /* */
    }
    setDismissed(true);
  };

  return (
    <div className="px-6 xl:px-8 mt-4 relative" role="status" aria-live="polite" data-testid="problems-banner">
      <Alert
        state={degraded ? "danger" : "warning"}
        size="medium"
        text={
          outage ? (
            <strong className="pr-8">{OUTAGE_LINE}</strong>
          ) : (
            <details className="pr-8" open={degraded}>
              <Summary>
                <strong>
                  {degraded ? "Loom is degraded" : "Loom is running with warnings"} — {problems.length}{" "}
                  {problems.length === 1 ? "problem" : "problems"}.
                </strong>
              </Summary>
              <ul className="mt-1.5 space-y-1.5">
                {problems.map((p) => (
                  <li key={p.code} className="text-xs" data-severity={p.severity}>
                    <Badge
                      text={p.severity}
                      state={p.severity === "error" ? "danger" : "warning"}
                      size="sm"
                      className="mr-1.5"
                    />
                    <span className="text-text">{p.message}</span> <span className="text-text-muted">Fix: </span>
                    <code className="code-inline text-xs break-words">{p.fix}</code>
                  </li>
                ))}
              </ul>
            </details>
          )
        }
      />
      <IconButton
        icon="cross"
        size="sm"
        label="Dismiss for this session"
        onClick={dismiss}
        className="absolute top-2 right-8 xl:right-10"
      />
    </div>
  );
}
