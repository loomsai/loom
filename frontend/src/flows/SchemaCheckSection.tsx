import { lazy, Suspense, useId, useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Loading } from "../components/ui";
import { checkSectionOpen, keepCheckSectionOpen } from "../lib/schemaChecks";
import type { SchemaCheckProps } from "./SchemaCheckPanel";

// The panel loads on the first open: a closed section costs the heading and the words.
const SchemaCheckPanel = lazy(() => import("./SchemaCheckPanel").then((m) => ({ default: m.SchemaCheckPanel })));

/**
 * "Schema check" beside a document in the Library's preview and a shared memory in its
 * drawer: whether the tables and columns the content names still exist in its source. A
 * disclosure, closed until a person opens it, and nothing is read while it is closed.
 * Whether it is kept open is remembered for the session, for both places.
 */
export function SchemaCheckSection(props: SchemaCheckProps) {
  const [open, setOpen] = useState(checkSectionOpen);
  const id = useId();
  // The heading matches the disclosures it follows: the preview's rows, the drawer's sections.
  const inPreview = props.target.kind === "document";
  const chevron = <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />;
  const toggle = () => {
    keepCheckSectionOpen(!open);
    setOpen(!open);
  };
  return (
    <section className={inPreview ? "border-t border-border" : ""}>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={id}
        onClick={toggle}
        className={
          inPreview
            ? "w-full flex items-center justify-between px-1 py-2.5 text-xs text-text-muted hover:text-text hover:bg-surface-2 transition-colors"
            : "w-full flex items-center gap-1.5 text-xs font-medium text-text-muted hover:text-text transition-colors mb-2"
        }
      >
        {!inPreview && (
          <>
            {chevron}
            <Icon name="table" size="xs" aria-hidden="true" />
          </>
        )}
        <span>Schema check</span>
        {inPreview && chevron}
      </button>
      {open && (
        <div id={id} className={inPreview ? "px-1" : ""}>
          <Suspense fallback={<Loading label="Loading schema check" />}>
            <SchemaCheckPanel {...props} />
          </Suspense>
        </div>
      )}
    </section>
  );
}
