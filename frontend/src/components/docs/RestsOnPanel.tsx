import { useEffect, useId, useRef } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import type { RestsOnOut, TextOwner } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import { UndecidedBadge } from "../ui";
import { SectionHeading } from "../ui/SectionHeading";

/** An entry's key as the reader may see it: the decision's address, else the entry as
 *  written (a `not_a_key` entry); "" for one the reader may not read or that could not be
 *  read, and for `limit_exceeded`. */
const keyForm = (e: RestsOnOut) => (e.key ? `${e.namespace}/${e.key}` : (e.declared ?? ""));

/** The Rests on panel: each decision the document's frontmatter names, with its scenario
 *  when readable and its state as the server words it; read-only. A changed entry offers
 *  see Possibly stale, which moves the focus to the decision mark's callout. Absent when
 *  the server sent no `rests_on` (an older server). */
export function RestsOnPanel({
  restsOn,
  owner,
  onShowMark,
  onRetry,
}: {
  restsOn: readonly RestsOnOut[] | null | undefined;
  owner: TextOwner | null | undefined;
  /** Moves focus to the decision mark's callout (each `changed` entry's control). */
  onShowMark: () => void;
  /** Reads the document again (`knowledge.get`) after a failed decision read, keeping the
   *  view mounted. */
  onRetry: () => void;
}) {
  const heading = useId();
  // Set by Retry until its answer: when every decision is read the line and its button
  // leave, so the focus moves to the heading; when not, Retry stays and keeps it.
  const retried = useRef(false);
  const unread = !!restsOn?.some((e) => e.state === "unread");
  useEffect(() => {
    if (!retried.current) return;
    retried.current = false;
    if (!unread) document.getElementById(heading)?.focus();
  }, [restsOn]);
  // A document that names no decision has nothing to show here.
  if (!restsOn?.length) return null;
  return (
    <section aria-labelledby={heading} className="border-t border-border pt-2 pb-3 text-xs">
      <SectionHeading id={heading} level={3} focusable label={docsText("ui.rests_on.title")} />
      {unread && (
        <p className="m-0 mb-2 flex flex-wrap items-center gap-2">
          <span>{docsText("ui.rests_on.unread")}</span>
          <Button
            type="secondary"
            htmlType="button"
            onClick={() => {
              retried.current = true;
              onRetry();
            }}
          >
            {docsText("ui.rests_on.retry")}
          </Button>
        </p>
      )}
      <ul className="m-0 list-none space-y-1 p-0">
        {restsOn.map((e, i) => (
          // Unreadable entries name no key: their place in the list keeps them apart.
          <li key={`${i}:${keyForm(e)}`} className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
            {keyForm(e) && <code>{keyForm(e)}</code>}
            {e.readable && e.scenario && <span>{e.scenario}</span>}
            {e.stage === "proposed" && <UndecidedBadge />}
            <span className="text-text-muted">
              {e.message}
              {e.state === "changed" && (
                <>
                  {"; "}
                  <Link component="button" type="button" size="sm" onClick={onShowMark}>
                    {docsText("ui.rests_on.see_stale")}
                  </Link>
                </>
              )}
            </span>
          </li>
        ))}
      </ul>
      {owner?.kind === "loom" && <p className="m-0 mt-2 text-text-muted">{docsText("ui.rests_on.set_by")}</p>}
    </section>
  );
}
