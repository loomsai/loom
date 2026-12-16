// A diagram from the code index as Mermaid source to copy: the PR packs tab's change diagram
// and Explore's calls diagram. The dashboard never renders the Mermaid text; it shows it as
// text (React escapes it) and copies it as the block GitHub draws in a comment.
import { type Ref, useLayoutEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { codeDiagram, type CodeDiagram, type CodeId, type CodeUnit } from "../../api";
import { CopyButton } from "../../components/CopyButton";
import { BusyButton } from "../../components/ui/BusyButton";
import { Loading, SectionHeading, Summary, TipTarget } from "../../components/ui";
import { DIAGRAM_CAUSE_WORDS, TIER_WORDS } from "../../lib/diagramWords";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { isOpAbsentNotMissing } from "../../lib/opAbsent";
import { focusViewHeading } from "../../lib/place";

/** A Mermaid block GitHub draws when pasted in a comment. */
export function mermaidBlock(mermaid: string): string {
  return `\`\`\`mermaid\n${mermaid.replace(/\n+$/, "")}\n\`\`\`\n`;
}

/** Why a diagram may miss nodes or edges, in words, with the server's codes after them. */
function incompleteTip(causes: string[]): string {
  if (causes.length === 0) return "The diagram may miss nodes or edges.";
  return `Why: ${causes.map((c) => DIAGRAM_CAUSE_WORDS[c] ?? c).join("; ")}. Codes: ${causes.join(", ")}.`;
}

/** A diagram read: its answer, or why it failed. */
type DiagramRead = { diagram: CodeDiagram } | { error: unknown };

/** The control that held the focus went with a read's answer: focus that fell to the page
 *  goes to `el`, else to the page's heading. Focus the person moved elsewhere stays. */
function landFocus(el: HTMLElement | null): void {
  const at = document.activeElement;
  if (at && at !== document.body) return;
  if (el) el.focus();
  else focusViewHeading();
}

export function MermaidSource({
  diagram,
  label,
  sourceRef,
}: {
  diagram: CodeDiagram;
  label: string;
  /** The focusable source region, for a caller that hands it the focus. */
  sourceRef?: Ref<HTMLElement>;
}) {
  const { causes, unplaced, nodes, edges } = diagram;
  return (
    <div className="space-y-2">
      <div className="text-xs text-text-muted">
        {/* The summary is written for agents (it names call fields), so it is the tip. */}
        <TipTarget tip={diagram.summary}>
          <span className="tabular">
            {`${fmtInt(nodes)} node${nodes === 1 ? "" : "s"}, ${fmtInt(edges)} edge${edges === 1 ? "" : "s"}`}
            {diagram.truncated ? " · cut to fit" : ""}
          </span>
        </TipTarget>
      </div>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-muted">
        <span>
          as of <span className="font-mono">{diagram.as_of.slice(0, 12)}</span>
        </span>
        {diagram.tier && <span>· {TIER_WORDS[diagram.tier] ?? diagram.tier}</span>}
        {diagram.epistemic !== "exact" && (
          <TipTarget tip={incompleteTip(causes)}>
            <Badge text="may be incomplete" state="neutral" size="sm" />
          </TipTarget>
        )}
      </div>
      <section
        ref={sourceRef}
        aria-label={`${label} as Mermaid`}
        // biome-ignore lint/a11y/noNoninteractiveTabindex: the source scrolls in this box, and the keyboard scrolls it only once it has focus
        tabIndex={0}
        // The arrows and Home/End scroll the source, not a row list around it (useRowNav).
        data-own-keys=""
        className="max-h-96 overflow-auto rounded-lg border border-border bg-surface-2"
      >
        <pre className="m-0 p-3 font-mono text-xs whitespace-pre">{diagram.mermaid}</pre>
      </section>
      <div className="flex flex-wrap items-center gap-3">
        <CopyButton label="Copy as Mermaid" text={() => mermaidBlock(diagram.mermaid)} className="" />
        <span className="text-xs text-text-muted">
          Paste it in a pull request comment and GitHub draws the diagram.
        </span>
      </div>
      {unplaced.length > 0 && (
        <details>
          <Summary className="text-xs">Lines the index could not place ({fmtInt(unplaced.length)})</Summary>
          <ul className="mt-1 space-y-0.5 text-xs font-mono text-text-muted break-all">
            {unplaced.map((site) => (
              <li key={site}>{site}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/** A pull request's change diagram: read on mount (`auto`, an expanded PR pack), or on a click
 *  (a PR number with no pack, which may be open). The caller keys it by namespace and PR. */
export function ChangeDiagram({ id, pr, auto }: { id: CodeId; pr: number; auto: boolean }) {
  // Each ask reads once: the mount's when `auto`, then each click.
  const [asks, setAsks] = useState(auto ? 1 : 0);
  const [busy, setBusy] = useState(auto);
  const [read, setRead] = useState<DiagramRead | null>(null);
  // Only a click's answer moves the focus (landFocus); the mount's own read moves none.
  const clicked = useRef(false);
  const source = useRef<HTMLElement>(null);
  const retry = useRef<HTMLButtonElement>(null);
  useAbortableEffect(
    (signal, live) => {
      if (asks === 0) return;
      setBusy(true);
      const settle = (r: DiagramRead) => {
        if (!live()) return;
        setRead(r);
        setBusy(false);
      };
      codeDiagram(id, { kind: "change", pr_number: pr }, { signal }).then(
        (diagram) => settle({ diagram }),
        (error) => settle({ error }),
      );
    },
    [id.org, id.namespace, pr, asks],
  );
  useLayoutEffect(() => {
    if (read === null || !clicked.current) return;
    clicked.current = false;
    landFocus("diagram" in read ? source.current : retry.current);
  }, [read]);
  const ask = () => {
    clicked.current = true;
    setAsks((n) => n + 1);
  };

  if (read === null)
    return auto ? (
      <Loading layout="inline" label="Drawing the change diagram" className="py-2" />
    ) : (
      <BusyButton type="secondary" htmlType="button" busy={busy} onClick={ask}>
        Draw the change diagram of PR #{pr}
      </BusyButton>
    );
  if ("error" in read) {
    // A server that draws no diagrams yet shows nothing.
    if (isOpAbsentNotMissing(read.error)) return null;
    return (
      <div className="flex flex-wrap items-center gap-2 py-2 text-xs">
        <span className="text-danger">Couldn't draw the change diagram: {errorLine(read.error, { read: true })}</span>
        <BusyButton ref={retry} type="secondary" htmlType="button" busy={busy} onClick={ask}>
          Try again
        </BusyButton>
      </div>
    );
  }
  return (
    <section className="w-full space-y-1 pt-2 text-left">
      <SectionHeading level={2} label="Change diagram" />
      <MermaidSource diagram={read.diagram} label="Change diagram" sourceRef={source} />
    </section>
  );
}

/** Explore's copy of a definition's calls diagram. The click starts the clipboard write and
 *  the read together, so the text arrives inside the gesture; the answer is kept, so a second
 *  click copies at once, and its source shows folded (open when the copy failed, to select). */
export function CallsDiagram({ id, unit }: { id: CodeId; unit: CodeUnit }) {
  const mounted = useMounted();
  const [read, setRead] = useState<DiagramRead | null>(null);
  const [copyFailed, setCopyFailed] = useState(false);
  const diagram = read && "diagram" in read ? read.diagram : null;
  const which = `${unit.symbol} at ${unit.path}:${unit.start_line}`;
  // A server that draws no diagrams yet shows nothing, and the button pressed goes with it.
  const absent = read !== null && "error" in read && isOpAbsentNotMissing(read.error);
  useLayoutEffect(() => {
    if (absent) landFocus(null);
  }, [absent]);
  const text = () => {
    if (diagram) return mermaidBlock(diagram.mermaid);
    // The failure a failed read left must not open the source this read draws before its copy settles.
    setCopyFailed(false);
    const asked = codeDiagram(
      id,
      // Without an id, path:line names this definition alone; a bare name may name several.
      unit.unit_id
        ? { kind: "calls", symbol_id: unit.unit_id }
        : { kind: "calls", name: `${unit.path}:${unit.start_line}` },
    );
    asked.then(
      (d) => mounted.current && setRead({ diagram: d }),
      (error) => mounted.current && setRead({ error }),
    );
    return asked.then((d) => mermaidBlock(d.mermaid));
  };

  if (absent) return null;
  return (
    <div className="mt-2 space-y-2">
      {/* The panel lists several definitions when a name is ambiguous: each name says which. */}
      <CopyButton
        label="Copy calls diagram"
        ariaLabel={`Copy calls diagram of ${which}`}
        text={text}
        onCopy={(copied) => setCopyFailed(!copied)}
        className=""
      />
      {read && "error" in read && (
        <div className="text-xs text-danger">
          Couldn't draw the calls diagram: {errorLine(read.error, { read: true })}
        </div>
      )}
      {diagram && (
        <details open={copyFailed || undefined}>
          <Summary className="text-xs">Calls diagram source</Summary>
          <div className="mt-2">
            <MermaidSource diagram={diagram} label={`Calls diagram of ${which}`} />
          </div>
        </details>
      )}
    </div>
  );
}
