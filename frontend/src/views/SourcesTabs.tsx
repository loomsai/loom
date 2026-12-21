import { useReducer, type ReactNode } from "react";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { TabTrigger } from "../components/ui/TabTrigger";
import { oneOf } from "../lib/oneOf";
import { setViewParam } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";

type SourcesTab = "sources" | "catalogue" | "live";

/** One name per tab of the Library's Sources panel. */
export const SOURCES_TABS: Record<SourcesTab, string> = { sources: "Sources", catalogue: "Catalogue", live: "Live" };
const TAB_IDS = Object.keys(SOURCES_TABS) as SourcesTab[];

/** What the Catalogue and Live tabs say until this server serves what fills them. */
export const CATALOGUE_EMPTY = "Each source's catalogue card shows here once this server serves the catalogue.";
export const LIVE_EMPTY = "Live sources show here once this server serves them.";

/**
 * The Library's Sources panel: the namespace's document sources, their catalogue cards and
 * its live sources, one tab each, for every reader. The open tab is in the address
 * (`?sources_tab=`; none is Sources), so a link opens it. Catalogue and Live read nothing:
 * the Library's load path keeps its reads.
 */
export function SourcesTabs({ list }: { list: ReactNode }) {
  // `setViewParam` patches the address without drawing its readers again: the page draws
  // again itself, and an unknown value reads as Sources.
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  const tab = oneOf(TAB_IDS, useUrlParam("sources_tab")) ?? "sources";
  const select = (next: SourcesTab) => {
    setViewParam("sources_tab", next === "sources" ? null : next);
    redraw();
  };
  return (
    <Tabs value={tab} onValueChange={(v) => select(oneOf(TAB_IDS, v) ?? "sources")}>
      <Tabs.TriggersList className="mb-3" aria-label="Document sources">
        {TAB_IDS.map((id) => (
          <TabTrigger key={id} value={id}>
            {SOURCES_TABS[id]}
          </TabTrigger>
        ))}
      </Tabs.TriggersList>
      <Tabs.Content value="sources">{list}</Tabs.Content>
      <Tabs.Content value="catalogue">
        <p className="text-sm text-text-muted">{CATALOGUE_EMPTY}</p>
      </Tabs.Content>
      <Tabs.Content value="live">
        <p className="text-sm text-text-muted">{LIVE_EMPTY}</p>
      </Tabs.Content>
    </Tabs>
  );
}
