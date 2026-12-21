import { useEffect, useId, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { Identity } from "../../api";
import { explainAccess } from "../../api/knowledgeSources";
import { Alert, described, fieldError, Loading, SectionHeading, Unavailable } from "../../components/ui";
import {
  accessCodeWords,
  ASKING,
  CODES_ONLY_NOTE,
  DOES_NOT_READ,
  EXPLAIN,
  EXPLAIN_HEADING,
  FILL_BOTH,
  ITEM_HINT,
  ITEM_LABEL,
  NOT_SERVED_LINE,
  PRINCIPAL_HINT,
  PRINCIPAL_LABEL,
  READS,
  REASONS,
  RESULT_FOR,
} from "../../lib/accessExplainWords";
import { callReason } from "../../lib/callReason";
import { firstFieldError } from "../../lib/errors";
import { asSentence, humanizeError } from "../../lib/errorWords";
import type { SourceCaller } from "../../lib/knowledgeSources";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { isOpAbsentNotMissing } from "../../lib/opAbsent";
import { useStore } from "../../lib/state";

type Field = "item" | "principal";
type Asked = Record<Field, string>;
type Shown =
  | { kind: "idle" }
  | { kind: "asking" }
  | { kind: "answered"; asked: Asked; reads: boolean; codes: readonly string[] }
  // The server does not serve the op.
  | { kind: "absent" }
  // Any other failure; a refusal of one field's value is shown under that field.
  | { kind: "refused"; line: string; field?: Field };

/** The refusal of a failed call: a field's own message under it, else the server's words. */
function refusalOf(e: unknown): Shown {
  if (isOpAbsentNotMissing(e)) return { kind: "absent" };
  const first = firstFieldError(e);
  const field = first?.loc[0];
  if (first && (field === "item" || field === "principal"))
    return { kind: "refused", field, line: asSentence(first.msg) };
  return { kind: "refused", line: humanizeError(e, { read: true }) };
}

/** One of the two inputs, with its hint and any refusal of its value under it. */
function ExplainField({
  id,
  label,
  hint,
  maxLength,
  value,
  error,
  onChange,
}: {
  id: string;
  label: string;
  hint: string;
  maxLength: number;
  value: string;
  error: string | null;
  onChange: (value: string) => void;
}) {
  return (
    <div>
      <TextField
        id={id}
        label={label}
        value={value}
        maxLength={maxLength}
        autoComplete="off"
        onChange={onChange}
        {...described(`${id}-hint`, fieldError(`${id}-error`, error))}
      />
      <p id={`${id}-hint`} className="mt-1 text-xs text-text-muted">
        {hint}
      </p>
    </div>
  );
}

/**
 * Explain access, in a source's Access section: a namespace admin, or a platform admin, names
 * one item and a person and reads whether that person can read the item now, with the reason
 * codes the server answers, in its order. Only `reads` and `codes` of the answer are read, so
 * no title or text of the item is ever shown; the result line echoes what was typed. An edit
 * clears the result, a second Explain drops the first one's answer, and nothing is kept once
 * the section closes.
 */
export function ExplainAccess({ place, caller }: { place: Pick<Identity, "org" | "namespace">; caller: SourceCaller }) {
  const id = useId();
  const read = useNamespaceRoleRead(place.namespace);
  const whoami = useStore((s) => s.whoami);
  const [typed, setTyped] = useState<Asked>({ item: "", principal: "" });
  const [shown, setShown] = useState<Shown>({ kind: "idle" });
  const asking = useRef<AbortController | null>(null);
  useEffect(() => () => asking.current?.abort(), []);
  if (!caller.admin && !caller.platformAdmin) return null;

  const asked: Asked = { item: typed.item.trim(), principal: typed.principal.trim() };
  const reason =
    callReason("knowledge.access.explain", read, whoami, place.namespace) ??
    (asked.item && asked.principal ? null : FILL_BOTH);
  const edit = (field: Field) => (value: string) => {
    asking.current?.abort();
    setTyped((t) => ({ ...t, [field]: value }));
    setShown({ kind: "idle" });
  };
  const explain = async () => {
    if (reason) return;
    asking.current?.abort();
    const ctl = new AbortController();
    asking.current = ctl;
    setShown({ kind: "asking" });
    try {
      const answer = await explainAccess(place, asked.item, asked.principal, { signal: ctl.signal });
      if (ctl.signal.aborted) return;
      const codes = Array.isArray(answer.codes) ? answer.codes.filter((c) => typeof c === "string") : [];
      setShown({ kind: "answered", asked, reads: answer.reads === true, codes });
    } catch (e) {
      if (!ctl.signal.aborted) setShown(refusalOf(e));
    }
  };
  const refusedAt = (field: Field) => (shown.kind === "refused" && shown.field === field ? shown.line : null);

  return (
    <section className="space-y-2">
      <SectionHeading label={EXPLAIN_HEADING} level={4} />
      <form
        aria-label={EXPLAIN_HEADING}
        className="space-y-2"
        onSubmit={(event) => {
          event.preventDefault();
          void explain();
        }}
      >
        <div className="grid gap-2 sm:grid-cols-2">
          <ExplainField
            id={`${id}item`}
            label={ITEM_LABEL}
            hint={ITEM_HINT}
            maxLength={2048}
            value={typed.item}
            error={refusedAt("item")}
            onChange={edit("item")}
          />
          <ExplainField
            id={`${id}principal`}
            label={PRINCIPAL_LABEL}
            hint={PRINCIPAL_HINT}
            maxLength={320}
            value={typed.principal}
            error={refusedAt("principal")}
            onChange={edit("principal")}
          />
        </div>
        <Unavailable reason={reason}>
          <Button type="secondary" htmlType="submit">
            {EXPLAIN}
          </Button>
        </Unavailable>
      </form>
      {shown.kind === "asking" && <Loading label={ASKING} layout="inline" />}
      {/* The region is there before the answer, so the answer is announced when it lands. */}
      <div role="status" aria-live="polite" className="space-y-1 text-sm">
        {shown.kind === "answered" && (
          <>
            <div className="flex flex-wrap items-center gap-2">
              <span className="break-all">{RESULT_FOR(shown.asked.principal, shown.asked.item)}</span>
              <Badge text={shown.reads ? READS : DOES_NOT_READ} state={shown.reads ? "success" : "neutral"} size="sm" />
            </div>
            <ul aria-label={REASONS} className="space-y-1">
              {shown.codes.map((code) => (
                <li key={code} className="flex flex-wrap items-baseline gap-2">
                  <code className="font-mono text-xs">{code}</code>
                  <span>{accessCodeWords(code)}</span>
                </li>
              ))}
            </ul>
            <p className="text-xs text-text-muted">{CODES_ONLY_NOTE}</p>
          </>
        )}
        {shown.kind === "absent" && <p>{NOT_SERVED_LINE}</p>}
      </div>
      {shown.kind === "refused" && !shown.field && <Alert role="alert" state="danger" text={shown.line} />}
    </section>
  );
}
