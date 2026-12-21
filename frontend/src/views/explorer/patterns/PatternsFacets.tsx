import type { ReactNode } from "react";
import { Chip, SectionHeading } from "../../../components/ui";
import {
  componentFacets,
  flagFacets,
  hasFacets,
  severityFacets,
  WINDOWS,
  type Board,
  type Facets,
  type Flag,
} from "./model";

/**
 * PatternsFacets — the left pane in Patterns mode. The
 * chips are the board's own vocabulary: components with their open
 * counts, the severities present, the three flags (untested, flaky,
 * bisected; untested only where the tracker records linked tests), and
 * the window the board and the gaps snapshot are asked for. Component,
 * severity and flag chips filter the board client-side and narrow a
 * cell's drill-down; the window re-asks the server.
 */

export interface PatternsFacetsProps {
  board: Board | null;
  facets: Facets;
  onFacets: (f: Facets) => void;
  trackerNamespace: string;
  kind: "tracker" | "code" | "none";
  restricted: boolean;
}

function toggle<T>(s: Set<T>, v: T): Set<T> {
  const n = new Set(s);
  if (n.has(v)) n.delete(v);
  else n.add(v);
  return n;
}

function Section({
  label,
  count,
  caption,
  hint,
  actions,
  children,
}: {
  label: string;
  count?: number;
  caption?: string;
  hint?: string;
  actions?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="pb-3 mb-3 border-b border-border last:border-b-0" aria-label={label}>
      <SectionHeading label={label} count={count} caption={caption} hint={hint} actions={actions} />
      {children}
    </section>
  );
}

export function PatternsFacets({ board, facets, onFacets, trackerNamespace, kind, restricted }: PatternsFacetsProps) {
  const linkCls = "underline text-text-muted hover:text-text";
  const comps = board ? componentFacets(board) : [];
  const sevs = board ? severityFacets(board) : [];
  const clear = hasFacets(facets) ? (
    <button
      type="button"
      onClick={() => onFacets({ ...facets, components: new Set(), severities: new Set(), flags: new Set() })}
      className={linkCls}
    >
      clear chips
    </button>
  ) : undefined;
  return (
    <aside aria-label="Facets" className="text-xs min-h-0 overflow-y-auto overscroll-contain pr-1">
      <Section
        label="tracker source"
        hint={
          kind === "code"
            ? "This code namespace is linked to a tracker namespace; every board and issue read here is answered by that namespace with your token."
            : "This tracker namespace answers its own questions: open issues counted per component and severity, the risk snapshot, and the issue / PR graph."
        }
      >
        <div className="flex flex-wrap items-center gap-1">
          <Chip label={trackerNamespace} mono />
          <Chip label={kind === "code" ? "bound code namespace" : "tracker namespace"} />
          {restricted && <Chip label="restricted" />}
        </div>
      </Section>

      <Section
        label="Window"
        caption={WINDOWS.find((w) => w.days === facets.days)?.label}
        hint="Open issues created in the window (all open = no window). The board and the risk snapshot are re-asked for the window; a cell's issue list is every open issue of the component regardless."
      >
        {/* biome-ignore lint/a11y/useSemanticElements: a labelled cluster of chip buttons, not form fields */}
        <div className="flex flex-wrap gap-1" role="group" aria-label="Window">
          {WINDOWS.map((w) => (
            <Chip
              key={w.days}
              label={w.label}
              selected={facets.days === w.days}
              onClick={() => onFacets({ ...facets, days: w.days })}
            />
          ))}
        </div>
      </Section>

      <Section
        label="Severity"
        count={sevs.length || undefined}
        caption={facets.severities.size ? `${facets.severities.size} on` : undefined}
        hint="The severity the tracker records on open issues (critical, major, medium, low; unrated when empty). A chip keeps only those columns and narrows a cell's issue list."
      >
        {sevs.length === 0 ? (
          <p className="text-text-subtle">Chips appear with the board.</p>
        ) : (
          <div className="flex flex-wrap gap-1">
            {sevs.map((s) => (
              <Chip
                key={s.severity}
                label={s.severity}
                count={s.open}
                countLabel="open"
                selected={facets.severities.has(s.severity)}
                onClick={() => onFacets({ ...facets, severities: toggle(facets.severities, s.severity) })}
              />
            ))}
          </div>
        )}
      </Section>

      <Section
        label="Flags"
        caption={facets.flags.size ? `${facets.flags.size} on` : undefined}
        hint="untested: no linked test is recorded, as on most open issues; flaky: a flaky-test issue; bisected: a bisect outcome is recorded. A chip keeps the cells with at least one such issue and narrows the drill-down to them."
        actions={clear}
      >
        <div className="flex flex-wrap gap-1">
          {flagFacets(board, facets.flags).map((f: Flag) => (
            <Chip
              key={f}
              label={f}
              selected={facets.flags.has(f)}
              onClick={() => onFacets({ ...facets, flags: toggle(facets.flags, f) })}
            />
          ))}
        </div>
      </Section>

      <Section
        label="Components"
        count={comps.length || undefined}
        caption={facets.components.size ? `${facets.components.size} on` : "most open first"}
        hint="The component the tracker assigns, with the open issues each carries. A chip keeps only those rows."
      >
        {comps.length === 0 ? (
          <p className="text-text-subtle">Chips appear with the board.</p>
        ) : (
          <div className="flex flex-wrap gap-1">
            {comps.map((c) => (
              <Chip
                key={c.component || "\u0000"}
                label={c.label}
                count={c.open}
                countLabel="open"
                selected={facets.components.has(c.component)}
                onClick={() => onFacets({ ...facets, components: toggle(facets.components, c.component) })}
              />
            ))}
          </div>
        )}
      </Section>
    </aside>
  );
}
