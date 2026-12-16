/** A place's rules for its documents: Agent drafts and the protected prefixes. The Settings
 *  dialog of a namespace and the Document rules dialog of a collection show the same
 *  controls; each saves through its own op. Only a person changes them, on a server that
 *  requires sign-in or answers its single user: the server decides, and these controls only
 *  keep a call it would refuse from being offered. */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import { type DocumentReview, isSingleUser, type ProtectedPrefix, type WhoAmI } from "../api";
import type { PrefixEdit } from "../api/documentRules";
import { docsText } from "../lib/docsText";
import { shortDay } from "../lib/format";
import { writerLabel } from "../lib/guardedWrite";
import { oneOf } from "../lib/oneOf";
import { notAPerson } from "../lib/reviewPolicy";
import { useStore } from "../lib/state";

/** At most this many prefixes, each at most this long (`document_review.PREFIXES_MAX`,
 *  `PREFIX_CHARS_MAX`). */
export const PREFIXES_MAX = 20;
export const PREFIX_CHARS_MAX = 1024;

/** Why the caller cannot change document rules, or null when the server may take it. */
export function rulesLockedReason(whoami: WhoAmI | null): string | null {
  if (whoami?.authenticated === false) return isSingleUser() ? null : docsText("ui.review.sign_in_off");
  return notAPerson(whoami) ? docsText("ui.review.not_a_person") : null;
}

interface ControlProps<T> {
  /** The dialog's own lock (the caller does not administer the place, or a save runs). */
  locked: boolean;
  /** Why the dialog is locked, said under the control; null when it is not. */
  lockedReason: string | null;
  /** Saves and reads the rules again: the refusal's words, or null once saved. */
  save: (value: T) => Promise<string | null>;
  idPrefix: string;
}

/** Agent drafts: Off, or Agent drafts. A pick of Agent drafts first says what it changes and
 *  saves from there; a pick of Off saves at once. */
export function AgentDraftsControl({
  stored,
  locked,
  lockedReason,
  save,
  idPrefix,
}: ControlProps<DocumentReview> & { stored: DocumentReview }) {
  const whoami = useStore((s) => s.whoami);
  const own = rulesLockedReason(whoami);
  const reason = own ?? lockedReason;
  const [picking, setPicking] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const pending = picking && stored === "off";
  const send = async (value: DocumentReview) => {
    const said = await save(value);
    setPicking(false);
    setRefused(said);
  };
  const hintId = `${idPrefix}-drafts-hint`;
  const reasonId = `${idPrefix}-drafts-reason`;
  return (
    <div>
      <Select
        label={docsText("ui.review.agent_drafts")}
        value={pending ? "agent_drafts" : stored}
        disabled={locked || reason !== null}
        triggerProps={{ "aria-describedby": reason ? `${hintId} ${reasonId}` : hintId }}
        onSelect={(v) => {
          const next = oneOf(["off", "agent_drafts"] as const, v);
          setRefused(null);
          setPicking(next === "agent_drafts");
          if (next === "off" && stored !== "off") void send("off");
        }}
        options={[
          { value: "off", label: docsText("ui.review.agent_drafts_off") },
          { value: "agent_drafts", label: docsText("ui.review.agent_drafts_on") },
        ]}
      />
      {/* The Agent drafts hint (PRD §6.3), with the single-user sentence on such a server. */}
      <p id={hintId} className="mt-1.5 text-xs leading-relaxed text-text-muted">
        {docsText("ui.review.agent_drafts_hint")}
        {isSingleUser() ? ` ${docsText("ui.review.single_user_hint")}` : ""}
      </p>
      {reason && (
        <p id={reasonId} className={own ? "mt-1 text-xs text-text-muted" : "sr-only"}>
          {reason}
        </p>
      )}
      {refused && (
        <p role="alert" className="mt-1 text-xs text-danger">
          {refused}
        </p>
      )}
      {pending && (
        <div className="mt-2 space-y-2 rounded-md border border-border p-3 text-sm" data-testid="agent-drafts-on">
          <p className="m-0">{docsText("ui.review.drafts_on")}</p>
          <ul className="m-0 list-disc space-y-0.5 pl-5">
            <li>{docsText("ui.review.drafts_on_held")}</li>
            <li>{docsText("ui.review.drafts_on_readers")}</li>
            <li>{docsText("ui.review.drafts_on_refused")}</li>
          </ul>
          <div className="flex gap-2">
            <Button type="primary" htmlType="button" onClick={() => void send("agent_drafts")} disabled={locked}>
              {docsText("ui.dialog.save")}
            </Button>
            <Button type="secondary" htmlType="button" onClick={() => setPicking(false)} disabled={locked}>
              {docsText("ui.dialog.cancel")}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

/** A prefix as the list shows it: "" covers every document of the place. */
export function prefixLabel(prefix: string): string {
  return prefix === "" ? docsText("ui.review.prefix_all") : prefix;
}

/** The protected prefixes: each with who set it and when, Remove, and Add. Each change is
 *  saved as one edit, which the caller applies to the list as stored when it sends it. */
export function ProtectedPrefixesControl({
  stored,
  locked,
  lockedReason,
  save,
  idPrefix,
}: ControlProps<PrefixEdit> & { stored: ProtectedPrefix[] }) {
  const whoami = useStore((s) => s.whoami);
  const own = rulesLockedReason(whoami);
  const reason = own ?? lockedReason;
  const off = locked || reason !== null;
  const [draft, setDraft] = useState("");
  const [refused, setRefused] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const prefixes = stored.map((p) => p.prefix);
  const send = async (edit: PrefixEdit) => {
    setBusy(true);
    const said = await save(edit);
    setBusy(false);
    setRefused(said);
    if (said === null) setDraft("");
  };
  const full = prefixes.length >= PREFIXES_MAX;
  const problem =
    draft === ""
      ? null
      : prefixes.includes(draft)
        ? docsText("ui.review.prefix_held")
        : draft.length > PREFIX_CHARS_MAX
          ? docsText("ui.review.prefix_too_long", { n: String(PREFIX_CHARS_MAX) })
          : full
            ? docsText("ui.review.prefixes_max", { n: String(PREFIXES_MAX) })
            : null;
  const hintId = `${idPrefix}-prefixes-hint`;
  return (
    <fieldset className="min-w-0 space-y-2" aria-describedby={hintId}>
      <legend className="mb-1 text-sm text-text">{docsText("ui.review.prefixes")}</legend>
      <p id={hintId} className="m-0 text-xs leading-relaxed text-text-muted">
        {docsText("ui.review.prefixes_hint")}
      </p>
      {reason && <p className={own ? "m-0 text-xs text-text-muted" : "sr-only"}>{reason}</p>}
      {stored.length === 0 ? (
        <p className="m-0 text-xs text-text-muted">{docsText("ui.review.prefixes_none")}</p>
      ) : (
        <ul className="m-0 list-none space-y-1 p-0">
          {stored.map((p) => {
            const day = shortDay(p.set_at);
            const name = writerLabel(p.set_by);
            const by = !name
              ? ""
              : day
                ? docsText("ui.review.prefix_set_by_day", { name, day })
                : docsText("ui.review.prefix_set_by", { name });
            return (
              <li key={p.prefix} className="flex items-center justify-between gap-2 text-sm">
                <span className="min-w-0">
                  <span className={p.prefix === "" ? "" : "font-mono"}>{prefixLabel(p.prefix)}</span>
                  {by && <span className="ml-2 text-xs text-text-muted">{by}</span>}
                </span>
                <Button
                  type="secondary"
                  htmlType="button"
                  disabled={off || busy}
                  aria-label={docsText("ui.review.prefix_remove", { prefix: prefixLabel(p.prefix) })}
                  onClick={() => void send({ remove: p.prefix })}
                >
                  {docsText("ui.review.remove")}
                </Button>
              </li>
            );
          })}
        </ul>
      )}
      <form
        className="flex items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          if (problem === null && draft !== "") void send({ add: draft });
        }}
      >
        <div className="min-w-0 flex-1">
          <TextField
            id={`${idPrefix}-prefix-add`}
            label={docsText("ui.review.prefix_add")}
            placeholder="rfc/"
            value={draft}
            disabled={off || busy}
            error={problem ?? undefined}
            onChange={(value) => {
              setDraft(value);
              setRefused(null);
            }}
          />
        </div>
        <Button type="secondary" htmlType="submit" disabled={off || busy || draft === "" || problem !== null}>
          {docsText("ui.review.add")}
        </Button>
      </form>
      {!prefixes.includes("") && (
        <Button type="empty" htmlType="button" disabled={off || busy || full} onClick={() => void send({ add: "" })}>
          {docsText("ui.review.protect_all_here")}
        </Button>
      )}
      {refused && (
        <p role="alert" className="m-0 text-xs text-danger">
          {refused}
        </p>
      )}
    </fieldset>
  );
}
