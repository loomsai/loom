/**
 * A repository's document check on its card: one knowledge.inspect of the trunk code
 * namespace when Check documents is pressed, never on render (a page of cards must not run
 * one report each), then how many findings it holds and the way to the Library's Checks for
 * that namespace.
 */
import { useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { inspectChecks } from "../api";
import { toast } from "../components/Toast";
import { BusyButton } from "../components/ui/BusyButton";
import { checkOutcomes, checkTotals } from "../lib/documentChecks";
import { docsText } from "../lib/docsText";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { useMounted } from "../lib/hooks";
import { useStore } from "../lib/state";

type State =
  | { kind: "idle" }
  | { kind: "busy" }
  | { kind: "done"; found: number; notRun: number }
  | { kind: "error"; message: string };

/** The Library's Checks of `namespace`, switching to it first. */
function openLibraryChecks(namespace: string): void {
  const s = useStore.getState();
  if (s.identity && s.identity.namespace !== namespace) {
    s.setIdentity({ ...s.identity, namespace });
    toast(docsText("ui.checks.switched", { namespace }), "info");
  }
  s.navigate("knowledge", { query: { checks: "1" } });
}

function foundLine(found: number, notRun: number): string {
  const line =
    found === 1 ? docsText("ui.checks.repo_found_one") : docsText("ui.checks.repo_found", { n: fmtInt(found) });
  if (notRun === 0) return line;
  const missed =
    notRun === 1 ? docsText("ui.checks.repo_not_run_one") : docsText("ui.checks.repo_not_run", { n: fmtInt(notRun) });
  return `${line} · ${missed}`;
}

export function RepoDocumentChecks({ org, namespace }: { org: string; namespace: string }) {
  const [state, setState] = useState<State>({ kind: "idle" });
  const mounted = useMounted();
  const run = async () => {
    setState({ kind: "busy" });
    try {
      // The counts alone: the Library lists the places.
      const report = await inspectChecks({ org, namespace, sample_limit: 0 });
      if (mounted.current) setState({ kind: "done", ...checkTotals(checkOutcomes(report)) });
    } catch (e) {
      if (mounted.current) setState({ kind: "error", message: humanizeError(e, { read: true }) });
    }
  };
  return (
    <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border pt-3 text-xs">
      <BusyButton busy={state.kind === "busy"} type="secondary" htmlType="button" onClick={() => void run()}>
        {docsText("ui.checks.repo_button")}
      </BusyButton>
      {state.kind === "done" && (
        <span role="status" className="tabular-nums">
          {foundLine(state.found, state.notRun)} ·{" "}
          <Link component="button" type="button" size="sm" onClick={() => openLibraryChecks(namespace)}>
            {docsText("ui.checks.open_library")}
          </Link>
        </span>
      )}
      {state.kind === "error" && (
        <span role="status" className="text-text-muted">
          {docsText("ui.checks.error", { message: state.message })}
        </span>
      )}
    </div>
  );
}
