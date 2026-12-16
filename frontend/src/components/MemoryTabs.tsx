import type { MouseEvent } from "react";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { isReferenceKind, kindOf } from "../lib/namespace";
import { navigationHref, useStore } from "../lib/state";

/**
 * Memories, Recall and Copy rules are one section with three tabs, not three rail
 * destinations. Recall is the "why did this rank here" tool over the same namespace's
 * memories, a mode of reading them, and Copy rules are what feeds the namespace from
 * another, so both sit under the Memories heading. Each page renders this strip under its
 * title; each is a route (`/memories`, `/recall`, `/copy-rules`), so deep links, Back and
 * the route budget hold. What the namespace's usage says as a whole is the assistant's
 * starters (the Memories header's Insights button).
 */
export type MemoryTab = "memories" | "recall" | "copy-rules";

const MEMORY_TABS: Array<{ id: MemoryTab; label: string; icon: IconName }> = [
  { id: "memories", label: "Memories", icon: "clock" },
  { id: "recall", label: "Recall", icon: "flask" },
  { id: "copy-rules", label: "Copy rules", icon: "copy" },
];

const modified = (e: MouseEvent) => e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0;

// A tab's id is its view's.
function tabHref(tab: MemoryTab): string {
  return navigationHref(tab, {});
}

function go(tab: MemoryTab) {
  const { navigate, setView } = useStore.getState();
  // Recall and Copy rules carry no query of their own.
  if (tab === "memories") navigate("memories", { query: {} });
  else setView(tab);
}

export function MemoryTabs({ active }: { active: MemoryTab }) {
  const namespace = useStore((s) => s.identity?.namespace ?? "");
  const mine = useStore((s) => s.myNamespaces);
  // Recall and Copy rules never open on a code namespace: on a repository's trunk, where
  // Memories opens for its review alone, there is no section to switch in.
  if (isReferenceKind(kindOf(namespace, mine))) return null;
  // Each tab is a link to its page, so a modified click still opens it in a new tab. The
  // panels are the pages themselves, so the triggers control no panel here.
  return (
    <Tabs
      value={active}
      onValueChange={(v) => {
        if (v !== active) go(v as MemoryTab);
      }}
      activationMode="manual"
      className="mb-4"
    >
      <Tabs.TriggersList aria-label="Memory section">
        {MEMORY_TABS.map((t) => (
          <Tabs.Trigger key={t.id} value={t.id} asChild>
            <a
              href={tabHref(t.id)}
              aria-controls={undefined}
              aria-current={t.id === active ? "page" : undefined}
              onMouseDown={(e) => {
                if (modified(e)) e.preventDefault();
              }}
              onClick={(e) => {
                if (!modified(e)) e.preventDefault();
              }}
              className="inline-flex items-center gap-1.5 no-underline"
            >
              <Icon name={t.icon} size="xs" aria-hidden="true" />
              {t.label}
            </a>
          </Tabs.Trigger>
        ))}
      </Tabs.TriggersList>
    </Tabs>
  );
}
