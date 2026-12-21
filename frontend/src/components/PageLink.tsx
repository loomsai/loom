import type { MouseEvent, ReactNode } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { isModifiedClick } from "../lib/graphLink";
import { loadHref, useStore, type View } from "../lib/state";

/** A link to a page of the dashboard in `namespace`: a plain click moves there, a modified
 *  one (a new tab or window) is the browser's, and so is any click on a link to another
 *  namespace than the page's; the browser loads `loadHref`'s address. `label` is the link's
 *  accessible name where its text alone, an id, does not say what opens; `mono` off draws
 *  words, not an id. */
export function PageLink({
  view,
  query,
  namespace,
  label,
  mono = true,
  children,
}: {
  view: View;
  query: Record<string, string>;
  namespace: string;
  label?: string;
  mono?: boolean;
  children: ReactNode;
}) {
  const navigate = useStore((s) => s.navigate);
  const home = useStore((s) => s.identity?.namespace);
  return (
    <Link
      href={loadHref(view, query, namespace)}
      size="sm"
      weight={mono ? "mono" : undefined}
      aria-label={label}
      onClick={(e: MouseEvent) => {
        // Another namespace's page is loaded: a navigation keeps this page's namespace, and
        // the page that opens would read it for what the link names.
        if (isModifiedClick(e) || namespace !== home) return;
        e.preventDefault();
        navigate(view, { query, namespace });
      }}
    >
      {children}
    </Link>
  );
}

/** The page that opens the record a reference names, or null for a reference no page
 *  opens: a run on the Runs page, a report on the Review queue's Reports tab. The id is
 *  everything after the first colon. */
export function referencePage(ref: string): { view: View; query: Record<string, string> } | null {
  const colon = ref.indexOf(":");
  if (colon < 0) return null;
  const id = ref.slice(colon + 1);
  if (!id) return null;
  const kind = ref.slice(0, colon);
  if (kind === "run") return { view: "runs", query: { run: id } };
  if (kind === "report") return { view: "admin:review_queue", query: { tab: "reports", report: id } };
  return null;
}
