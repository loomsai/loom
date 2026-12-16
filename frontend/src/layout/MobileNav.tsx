import { Suspense, lazy, useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import { runsBadgeLabel } from "../api/runsNeedYou";
import { useStore, viewHref } from "../lib/state";
import { MAIN, NavBadge, type NavItem } from "./Sidebar";
import { ACTIVE, PRIMARY_IDS, primaryView } from "./mobileTabs";

// The "More" sheet opens on a click: a chunk of its own.
const MoreSheet = lazy(() => import("./MobileMore"));

/**
 * Phone navigation (below `md`): three primary tabs and a "More" dialog (./MobileMore.tsx;
 * Click UI's dialog fills the screen below 640 px). The assistant opens from the top bar's
 * Ask AI button.
 */
const PRIMARY: NavItem[] = MAIN.filter((m) => PRIMARY_IDS.includes(m.id));

// One tab of the bar: its icon over its word.
const TAB = "relative flex flex-col items-center justify-center gap-0.5 flex-1 min-w-0 min-h-14";

export function MobileNav() {
  const view = useStore((s) => s.view);
  const setView = useStore((s) => s.setView);
  const [open, setOpen] = useState(false);
  const moreActive = !PRIMARY_IDS.includes(primaryView(view));
  // The sidebar stays mounted below md and reads the Runs badge; the tab shows its count.
  const runsNeedYou = useStore((s) => s.runsNeedYou);

  return (
    <>
      <nav
        aria-label="Sections"
        className="workspace-mobile-nav md:hidden border-t border-border flex items-stretch shrink-0"
      >
        {PRIMARY.map((p) => {
          const active = primaryView(view) === p.id;
          const badge = p.id === "runs" ? runsNeedYou : null;
          return (
            <a
              key={p.id}
              href={viewHref(p.id)}
              onClick={(e) => {
                if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
                e.preventDefault();
                setView(p.id);
              }}
              className={`${TAB} transition-colors no-underline hover:no-underline ${
                active ? `${ACTIVE} text-text` : "text-text-muted"
              }`}
              aria-current={active ? "page" : undefined}
            >
              {/* The current tab carries the selected fill and a bar, not only a text colour. */}
              {active && <span aria-hidden="true" className="absolute inset-x-3 top-0 h-0.5 rounded-b bg-accent" />}
              <Icon name={p.icon} size="md" aria-hidden="true" />
              <span className="text-xs font-medium">{p.label}</span>
              {/* Pinned beside the icon, so the word stays centred under it. */}
              {!!badge && (
                <span className="absolute top-1 left-1/2 ml-1.5">
                  <NavBadge count={badge} tone="default" collapsed={false} label={runsBadgeLabel(badge)} />
                </span>
              )}
            </a>
          );
        })}
        <button
          type="button"
          onClick={() => setOpen(true)}
          aria-haspopup="dialog"
          aria-expanded={open}
          className={`${TAB} ${moreActive ? `${ACTIVE} text-text` : "text-text-muted"}`}
        >
          {moreActive && <span aria-hidden="true" className="absolute inset-x-3 top-0 h-0.5 rounded-b bg-accent" />}
          <Icon name="dots-horizontal" size="md" aria-hidden="true" />
          <span className="text-xs font-medium">More</span>
        </button>
      </nav>

      {open && (
        <Suspense fallback={null}>
          <MoreSheet onClose={() => setOpen(false)} />
        </Suspense>
      )}
    </>
  );
}
