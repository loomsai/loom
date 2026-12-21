import type { View } from "../lib/state";

/** The bottom nav's page tabs; every other page is in its "More" sheet. */
export const PRIMARY_IDS: View[] = ["memories", "knowledge", "runs"];

/** Whether a rail item is a tab of the bottom nav: a primary view opened without a query.
 *  Document sources opens the Library with one, so the bar keeps one Library tab and the
 *  More sheet lists Document sources. */
export const isPrimaryTab = (m: { id: View; query?: Record<string, string> }): boolean =>
  PRIMARY_IDS.includes(m.id) && !m.query;

/** The current tab and sheet entry use the rail's selected fill. */
export const ACTIVE = "workspace-nav-current";

/** The tab a view counts under: the Memories section's other routes are Memories. */
export function primaryView(view: View): View {
  return view === "recall" || view === "copy-rules" ? "memories" : view;
}
