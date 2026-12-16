import { useEffect, useId, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  SPEAKER_PREVIEW_MS,
  speakerPreview,
  type PerDocument,
  type SpeakerPreview,
  type SpeakerPreviewBody,
  type SpeakerPreviewDocument,
  type SpeakerPreviewNamespace,
} from "../../api/speakerErasure";
import { useIdentity, useStore } from "../../lib/state";
import { hasOrgAdminClaim } from "../../lib/role";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, ChoiceGroup, Chip, SectionHeading, TipTarget, type AlertProps } from "../../components/ui";

/** Rows a document group shows at first, and each "Show more" adds. */
export const GROUP_PAGE = 50;
/** The most namespaces one preview names (the server's bound). */
const MAX_NAMED = 500;

const ITEM_NOUNS: Record<string, [string, string]> = {
  meeting_transcript: ["transcript", "transcripts"],
  slack_thread: ["Slack thread", "Slack threads"],
  slack_channel_day: ["Slack channel day", "Slack channel days"],
};
const BASIS: Record<SpeakerPreviewDocument["match_basis"], string> = {
  email: "email",
  slack_id: "Slack ID",
  name_only: "name only",
};
const TIMED_OUT = "The preview took too long. Preview fewer namespaces, or try again.";

type Where = "here" | "chosen" | "all";
type Ns = string;

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

function nounOf(itemType: string, n: number): string {
  const [one, many] = ITEM_NOUNS[itemType] ?? ["document", "documents"];
  return n === 1 ? one : many;
}

function day(value: string | null): string {
  return value ? value.slice(0, 10) : "no date";
}

/** The values a field holds: one per line, and with `commas` also comma-separated. */
export function listed(text: string, commas: boolean): string[] {
  const parts = text.split(commas ? /[\n,]/ : /\n/).map((v) => v.trim());
  return [...new Set(parts.filter(Boolean))];
}

/** The selection an answer previewed: per document, the names an erasure removes. */
export function selectionOf(answer: SpeakerPreview): PerDocument<string[]> {
  const out: PerDocument<string[]> = {};
  for (const b of answer.namespaces) {
    out[b.namespace] = Object.fromEntries(b.documents.map((d) => [d.source_uri, d.selected_names]));
  }
  return out;
}

function sameNames(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every((n) => b.includes(n));
}

/** What a later preview sends of the choices: only the documents narrowed from every
 *  matched name, each with the names `added` since the answer. A document the selection
 *  does not name erases every name matched in it, so a name added later is selected
 *  wherever it matches, as in a narrowed document; the server keeps only names that match. */
export function narrowedSelection(
  answer: SpeakerPreview,
  selection: PerDocument<string[]>,
  added: string[],
): PerDocument<string[]> {
  const out: PerDocument<string[]> = {};
  for (const b of answer.namespaces) {
    for (const d of b.documents) {
      const picked = selection[b.namespace]?.[d.source_uri] ?? d.selected_names;
      if (sameNames(picked, d.matched_names)) continue;
      const names = picked.length > 0 ? [...picked, ...added.filter((n) => !picked.includes(n))] : [];
      (out[b.namespace] ??= {})[d.source_uri] = names;
    }
  }
  return out;
}

/** What a later preview compares with: each listed document's turn hashes and revision.
 * A namespace that listed none is left out, so the server keeps it a light block. */
export function earlierOf(answer: SpeakerPreview): Pick<SpeakerPreviewBody, "earlier" | "earlier_revisions"> {
  const earlier: PerDocument<string[]> = {};
  const earlier_revisions: PerDocument<number> = {};
  for (const b of answer.namespaces) {
    if (b.documents.length === 0) continue;
    earlier[b.namespace] = Object.fromEntries(b.documents.map((d) => [d.source_uri, d.turn_sha256s]));
    earlier_revisions[b.namespace] = Object.fromEntries(b.documents.map((d) => [d.source_uri, d.revision]));
  }
  return { earlier, earlier_revisions };
}

/** "Found in 18 transcripts and 4 Slack threads in 2 namespaces: 312 turns." */
export function foundLine(answer: SpeakerPreview): string {
  const byType = new Map<string, number>();
  let turns = 0;
  const places = answer.namespaces.filter((b) => b.documents.length > 0);
  for (const d of places.flatMap((b) => b.documents)) {
    const kind = ITEM_NOUNS[d.item_type] ? d.item_type : "other";
    byType.set(kind, (byType.get(kind) ?? 0) + 1);
    turns += d.turns;
  }
  const kinds = [...byType].map(([kind, n]) => `${n.toLocaleString()} ${nounOf(kind, n)}`);
  const what = kinds.length > 1 ? `${kinds.slice(0, -1).join(", ")} and ${kinds[kinds.length - 1]}` : kinds[0];
  const where = places.length > 1 ? ` in ${places.length} namespaces` : "";
  return `Found in ${what}${where}: ${plural(turns, "turn", "turns")}.`;
}

interface Group {
  key: string;
  namespace: Ns;
  source: string;
  documents: SpeakerPreviewDocument[];
  nameOnly: boolean;
}

/** Documents by namespace, then by source; the groups holding a name-only match first. */
export function groupsOf(answer: SpeakerPreview): Group[] {
  const groups = new Map<string, Group>();
  for (const b of answer.namespaces) {
    for (const d of b.documents) {
      const key = `${b.namespace}\u0000${d.source_name}`;
      const g = groups.get(key) ?? {
        key,
        namespace: b.namespace,
        source: d.source_name,
        documents: [],
        nameOnly: false,
      };
      g.documents.push(d);
      g.nameOnly ||= d.match_basis === "name_only";
      groups.set(key, g);
    }
  }
  return [...groups.values()].sort(
    (a, b) =>
      Number(b.nameOnly) - Number(a.nameOnly) ||
      a.namespace.localeCompare(b.namespace) ||
      a.source.localeCompare(b.source),
  );
}

/** The page that previews one person's words in meetings and chats: who, then where their
 *  words are and what an erasure would change. It erases nothing. Identifiers and the
 *  answer stay in component state only: a reload returns to the erasures table. */
export function SpeakerErasure({ onBack }: { onBack: () => void }) {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const orgAdmin = hasOrgAdminClaim(whoami);
  const [where, setWhere] = useState<Where>(orgAdmin && !identity.namespace ? "chosen" : "here");
  const [chosen, setChosen] = useState<string[]>([]);
  const [emails, setEmails] = useState("");
  const [slackIds, setSlackIds] = useState("");
  const [names, setNames] = useState("");
  const [answer, setAnswer] = useState<SpeakerPreview | null>(null);
  // The namespaces and names the answer's request named: Preview again sends the
  // namespaces again, and adds the names chosen since to the narrowed documents.
  const [asked, setAsked] = useState<string[]>([]);
  const [askedNames, setAskedNames] = useState<string[]>([]);
  const [selection, setSelection] = useState<PerDocument<string[]>>({});
  const [suggested, setSuggested] = useState<string[]>([]);
  const [changed, setChanged] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const call = useRef<AbortController | null>(null);
  const headingId = useId();
  useEffect(() => () => call.current?.abort(), []);

  const typedNames = listed(names, false);
  const identifiers = {
    emails: listed(emails, true),
    slack_user_ids: listed(slackIds, true),
    speaker_names: [...typedNames, ...suggested.filter((s) => !typedNames.includes(s))],
  };
  const someone = identifiers.emails.length + identifiers.slack_user_ids.length + identifiers.speaker_names.length > 0;
  const named = where === "all" ? ["*"] : where === "chosen" ? chosen : identity.namespace ? [identity.namespace] : [];
  const ready = someone && named.length > 0 && named.length <= MAX_NAMED && busy === null;

  const run = async (namespaces: string[], again: boolean) => {
    const controller = new AbortController();
    call.current = controller;
    const searching =
      namespaces[0] === "*"
        ? "all your namespaces"
        : namespaces.length === 1
          ? "this namespace"
          : `${namespaces.length.toLocaleString()} namespaces`;
    setBusy(`Searching ${searching} for this person's words. This can take up to a minute.`);
    setFailure(null);
    const body: SpeakerPreviewBody = { namespaces, identifiers };
    if (again && answer) {
      const added = identifiers.speaker_names.filter((n) => !askedNames.includes(n));
      Object.assign(body, { selection: narrowedSelection(answer, selection, added) }, earlierOf(answer));
    }
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(SPEAKER_PREVIEW_MS)]);
      const next = await speakerPreview(identity.org, body, signal);
      setAnswer(next);
      setAsked(namespaces);
      setAskedNames(identifiers.speaker_names);
      setSelection(selectionOf(next));
      setChanged(false);
      requestAnimationFrame(() => document.getElementById(headingId)?.focus());
    } catch (e) {
      // Cancel returns to where it came from, every entry and choice kept, with no message.
      if (controller.signal.aborted) return;
      const name = typeof e === "object" && e !== null && "name" in e ? String(e.name) : "";
      if (name === "TimeoutError") setFailure(TIMED_OUT);
      else if (e instanceof ApiError && e.code === "HOLDS_UNREADABLE") setFailure(e.serverMessage || e.message);
      else setFailure(humanizeError(e, { read: true }));
    } finally {
      if (call.current === controller) {
        call.current = null;
        setBusy(null);
      }
    }
  };

  const leave = async () => {
    if (answer && !(await confirmAction({ title: "Leave this erasure?", message: "Your choices are lost." }))) return;
    onBack();
  };

  const choose = (next: PerDocument<string[]>) => {
    setSelection(next);
    setChanged(true);
  };

  return (
    <div className="space-y-4">
      <nav aria-label="Breadcrumb" className="text-sm">
        <Link component="button" type="button" size="sm" onClick={() => void leave()}>
          Erasures
        </Link>
        <span aria-hidden="true"> › </span>
        <span aria-current="page">Erase a person's words</span>
      </nav>
      <SectionHeading id={headingId} level={2} focusable label="Erase a person's words" />
      {busy !== null && (
        <div className="flex items-center gap-3">
          <span role="status" className="text-sm">
            {busy}
          </span>
          <Button type="secondary" htmlType="button" onClick={() => call.current?.abort()}>
            Cancel
          </Button>
        </div>
      )}
      {failure && (
        <Notice role="alert" state="danger" text={failure}>
          <Button
            type="secondary"
            htmlType="button"
            disabled={answer === null ? !ready : busy !== null}
            onClick={() => void (answer === null ? run(named, false) : run(asked, true))}
          >
            Preview again
          </Button>
        </Notice>
      )}
      {answer === null ? (
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            if (ready) void run(named, false);
          }}
        >
          {orgAdmin ? (
            <ChoiceGroup
              label="Where"
              value={where}
              onChange={setWhere}
              disabled={busy !== null}
              options={[
                ...(identity.namespace
                  ? [{ value: "here" as const, label: `This namespace (${identity.namespace})` }]
                  : []),
                { value: "chosen", label: "Chosen namespaces" },
                { value: "all", label: "All namespaces" },
              ]}
            />
          ) : (
            <p className="text-sm">
              Namespace: <span className="font-mono">{identity.namespace}</span>
            </p>
          )}
          {orgAdmin && where === "chosen" && (
            <fieldset className="max-h-48 space-y-1 overflow-y-auto">
              <legend className="text-sm font-medium">Namespaces</legend>
              {(mine ?? [])
                .filter((m) => m.status !== "pending")
                .map((m) => (
                  <Checkbox
                    key={m.namespace}
                    label={m.namespace}
                    checked={chosen.includes(m.namespace)}
                    disabled={busy !== null}
                    onCheckedChange={(on) =>
                      setChosen((c) => (on === true ? [...c, m.namespace] : c.filter((n) => n !== m.namespace)))
                    }
                  />
                ))}
            </fieldset>
          )}
          <Field
            label="Email addresses"
            helper="The most precise: matches Zoom participants and Slack members."
            value={emails}
            onChange={setEmails}
            disabled={busy !== null}
          />
          <Field
            label="Slack member IDs"
            helper="Usually not needed: Loom finds them from the email when the Slack app may read emails."
            value={slackIds}
            onChange={setSlackIds}
            disabled={busy !== null}
          />
          <Field
            label="Names as they appear in transcripts"
            helper="Exact match, one per line. It can include other people with the same name. After the first preview, Loom suggests names this person appears under."
            value={names}
            onChange={setNames}
            disabled={busy !== null}
          />
          <Button type="primary" htmlType="submit" disabled={!ready}>
            Preview
          </Button>
        </form>
      ) : (
        <PreviewStep
          answer={answer}
          selection={selection}
          onChoose={choose}
          suggested={suggested}
          onSuggest={(label) => {
            setSuggested((s) => (s.includes(label) ? s.filter((x) => x !== label) : [...s, label]));
            setChanged(true);
          }}
          changed={changed}
          busy={busy !== null}
          onAgain={() => void run(asked, true)}
          onUnchecked={() => void run(answer.unchecked_namespaces.slice(0, MAX_NAMED), false)}
          onBack={() => void leave()}
        />
      )}
    </div>
  );
}

/** An alert and the one action that answers it, below it. */
function Notice({ children, ...alert }: AlertProps & { children: React.ReactNode }) {
  return (
    <div className="space-y-2">
      <Alert {...alert} />
      {children}
    </div>
  );
}

function Field({
  label,
  helper,
  value,
  onChange,
  disabled,
}: {
  label: string;
  helper: string;
  value: string;
  onChange: (v: string) => void;
  disabled: boolean;
}) {
  const id = useId();
  return (
    <div className="space-y-1">
      <TextAreaField
        label={label}
        value={value}
        onChange={onChange}
        readOnly={disabled}
        rows={2}
        aria-describedby={id}
      />
      <p id={id} className="text-xs text-text-muted">
        {helper}
      </p>
    </div>
  );
}

function PreviewStep({
  answer,
  selection,
  onChoose,
  suggested,
  onSuggest,
  changed,
  busy,
  onAgain,
  onUnchecked,
  onBack,
}: {
  answer: SpeakerPreview;
  selection: PerDocument<string[]>;
  onChoose: (next: PerDocument<string[]>) => void;
  suggested: string[];
  onSuggest: (label: string) => void;
  changed: boolean;
  busy: boolean;
  onAgain: () => void;
  onUnchecked: () => void;
  onBack: () => void;
}) {
  const blocks = answer.namespaces;
  const docs = blocks.flatMap((b) => b.documents);
  // With several namespaces a line says which one it is about.
  const where = (ns: Ns) => (blocks.length > 1 ? `${ns}: ` : "");
  const unchecked = blocks.flatMap((b) => b.unchecked.map((u) => ({ ns: b.namespace, ...u })));
  const suggestions = blocks.flatMap((b) => b.name_suggestions.map((s) => ({ ns: b.namespace, ...s })));
  const left = answer.unchecked_namespaces.length;
  const setDoc = (ns: Ns, uri: string, names: string[]) =>
    onChoose({ ...selection, [ns]: { ...selection[ns], [uri]: names } });

  return (
    <div className="space-y-4">
      {changed && (
        <Notice state="info" text="Your choices changed. Preview again to see what this selection would erase.">
          <Button type="primary" htmlType="button" disabled={busy} onClick={onAgain}>
            Preview again
          </Button>
        </Notice>
      )}
      {unchecked.map((u) => (
        <Alert key={`${u.ns}/${u.source_name}/${u.reason}`} state="warning" text={`${where(u.ns)}${u.hint}`} />
      ))}
      {left > 0 && (
        <Notice state="warning" text={`${plural(left, "namespace was", "namespaces were")} not checked.`}>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onUnchecked}>
            Preview those namespaces
          </Button>
        </Notice>
      )}
      {blocks.flatMap((b) =>
        b.resolved.map((r) => (
          <p key={`${b.namespace}/${r.workspace}/${r.email}`} className="text-sm">
            {where(b.namespace)}
            {r.email} is {r.member_ids.join(", ")} in the Slack workspace {r.workspace}.
          </p>
        )),
      )}
      {blocks.map((b) => (
        <HeldLine key={b.namespace} block={b} />
      ))}
      <p className="text-sm font-medium">
        {docs.length > 0 ? foundLine(answer) : "No match by these identifiers in the documents Loom could check."}
      </p>
      {suggestions.length > 0 && (
        <fieldset className="space-y-1">
          <legend className="text-sm font-medium">Names this person may appear under</legend>
          {suggestions.map((s) => (
            <div key={`${s.ns}/${s.label}`}>
              <Checkbox
                label={`${s.label} (${where(s.ns)}${s.sources.map((src) => `${plural(src.items, "document", "documents")} of ${src.name || "uploads"}`).join(", ")})`}
                checked={suggested.includes(s.label)}
                disabled={busy}
                onCheckedChange={() => onSuggest(s.label)}
              />
              {s.sample_turn && <p className="ml-6 text-xs text-text-muted">“{s.sample_turn}”</p>}
            </div>
          ))}
        </fieldset>
      )}
      {groupsOf(answer).map((g) => (
        <DocumentGroup
          key={g.key}
          group={g}
          selection={selection[g.namespace] ?? {}}
          busy={busy}
          onDoc={(uri, names) => setDoc(g.namespace, uri, names)}
          onAll={(names) => onChoose({ ...selection, [g.namespace]: { ...selection[g.namespace], ...names } })}
        />
      ))}
      {blocks
        .filter((b) => b.documents_more > 0)
        .map((b) => (
          <p key={b.namespace} className="text-sm">
            {b.documents.length.toLocaleString()} of {(b.documents.length + b.documents_more).toLocaleString()}{" "}
            documents in {b.namespace} are listed. Erasing also removes this person's turns from the{" "}
            {plural(b.documents_more, "other that matches", "others that match")} by email or Slack ID, never from
            name-only ones.
          </p>
        ))}
      <Titles blocks={blocks} />
      <Decisions blocks={blocks} />
      {blocks.flatMap((b) => b.changes).length > 0 && (
        <ul className="list-disc pl-5 text-sm">
          {blocks.flatMap((b) =>
            b.changes.map((c, i) => (
              <li key={`${b.namespace}/${i}`}>
                {where(b.namespace)}
                {c}
              </li>
            )),
          )}
        </ul>
      )}
      <p className="text-sm">Nothing was erased.</p>
      <Button type="secondary" htmlType="button" onClick={onBack}>
        Back to erasures
      </Button>
    </div>
  );
}

function HeldLine({ block }: { block: SpeakerPreviewNamespace }) {
  const held = block.documents.filter((d) => d.on_hold);
  if (held.length === 0) return null;
  const ids = [...new Set(held.flatMap((d) => d.hold_ids))].sort().join(", ");
  const turns = held.reduce((n, d) => n + d.turns, 0);
  const kinds = new Set(held.map((d) => d.item_type));
  const noun = kinds.size === 1 ? nounOf([...kinds][0], held.length) : held.length === 1 ? "document" : "documents";
  return (
    <p className="text-sm">
      {held.length.toLocaleString()} {noun} {held.length === 1 ? "is" : "are"} on legal hold {ids}: this person's{" "}
      {plural(turns, "turn", "turns")} in {held.length === 1 ? "it stay" : "them stay"} searchable until the hold is
      released, and an erasure would erase them then.
    </p>
  );
}

function DocumentGroup({
  group,
  selection,
  busy,
  onDoc,
  onAll,
}: {
  group: Group;
  selection: Record<string, string[]>;
  busy: boolean;
  onDoc: (uri: string, names: string[]) => void;
  onAll: (names: Record<string, string[]>) => void;
}) {
  const [open, setOpen] = useState(group.nameOnly);
  const [shown, setShown] = useState(GROUP_PAGE);
  const bodyId = useId();
  const picked = (d: SpeakerPreviewDocument) => selection[d.source_uri] ?? d.selected_names;
  const on = group.documents.filter((d) => picked(d).length > 0).length;
  const turns = group.documents.reduce((n, d) => n + (picked(d).length > 0 ? d.turns : 0), 0);
  const source = group.source || "Uploads";
  const label = `${group.namespace} · ${source} · ${plural(group.documents.length, "document", "documents")} · ${plural(turns, "turn", "turns")}`;
  const all = on === group.documents.length;
  return (
    <section className="space-y-2">
      <div className="flex items-start gap-2">
        <Checkbox
          aria-label={`Every document of ${source} in ${group.namespace}`}
          checked={all ? true : on > 0 ? "indeterminate" : false}
          disabled={busy}
          onCheckedChange={() =>
            onAll(Object.fromEntries(group.documents.map((d) => [d.source_uri, all ? [] : d.matched_names])))
          }
        />
        <SectionHeading level={3} label={label} fold={{ open, onToggle: () => setOpen((o) => !o), controls: bodyId }} />
      </div>
      {group.nameOnly && <p className="text-sm">Name only: these can be other people with the same name.</p>}
      <div id={bodyId} hidden={!open}>
        {open && (
          <Table
            aria-label={label}
            size="sm"
            headers={[{ label: "Document" }, { label: "Names" }, { label: "Match", width: "96px" }, { label: "State" }]}
            rows={group.documents.slice(0, shown).map((d) => {
              const names = picked(d);
              const title = d.title || "Untitled";
              return {
                id: d.source_uri,
                items: [
                  {
                    label: (
                      <Checkbox
                        label={`${title} · ${day(d.item_time)}`}
                        checked={names.length > 0}
                        disabled={busy}
                        onCheckedChange={() => onDoc(d.source_uri, names.length > 0 ? [] : d.matched_names)}
                      />
                    ),
                  },
                  {
                    label: (
                      <span className="flex flex-wrap gap-1">
                        {d.matched_names.map((n) => (
                          <Chip
                            key={n}
                            label={n}
                            selected={names.includes(n)}
                            disabled={busy}
                            ariaLabel={`${n} in ${title}`}
                            onClick={() =>
                              onDoc(
                                d.source_uri,
                                names.includes(n)
                                  ? names.filter((x) => x !== n)
                                  : d.matched_names.filter((x) => x === n || names.includes(x)),
                              )
                            }
                          />
                        ))}
                      </span>
                    ),
                  },
                  {
                    label: (
                      <Badge
                        text={BASIS[d.match_basis]}
                        state={d.match_basis === "name_only" ? "warning" : "neutral"}
                        size="sm"
                      />
                    ),
                  },
                  { label: <DocumentState doc={d} on={names.length > 0} /> },
                ],
              };
            })}
          />
        )}
        {open && group.documents.length > shown && (
          <Button type="secondary" htmlType="button" onClick={() => setShown((n) => n + GROUP_PAGE)}>
            Show {Math.min(GROUP_PAGE, group.documents.length - shown)} more
          </Button>
        )}
      </div>
    </section>
  );
}

function DocumentState({ doc, on }: { doc: SpeakerPreviewDocument; on: boolean }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-1 text-xs">
      {!on ? "Left out" : doc.participant_only ? "Participant only" : plural(doc.turns, "turn", "turns")}
      {doc.deleted && (
        <TipTarget tip="Erasing removes it for good: it can no longer be restored">
          <Badge text="Deleted, still restorable" state="neutral" size="sm" />
        </TipTarget>
      )}
      {doc.on_hold && <Badge text={`Legal hold ${doc.hold_ids.join(", ")}`} state="warning" size="sm" />}
    </span>
  );
}

function Titles({ blocks }: { blocks: SpeakerPreviewNamespace[] }) {
  const titles = blocks.flatMap((b) => b.titles_naming.map((t) => ({ ns: b.namespace, ...t })));
  if (titles.length === 0) return null;
  const citing = titles.filter((t) => t.can_retitle).reduce((n, t) => n + t.decisions_citing, 0);
  const retitled = titles.filter((t) => t.can_retitle).length;
  return (
    <section className="space-y-2">
      <SectionHeading level={3} label="Titles that name this person" />
      <ul className="space-y-1 text-sm">
        {titles.map((t) => (
          <li key={`${t.ns}/${t.source_uri}`}>
            “{t.title}” · {t.can_retitle ? "Would be retitled" : "Kept: Slack owns the channel name"}
          </li>
        ))}
      </ul>
      {citing > 0 && (
        <p className="text-sm">
          Retitling {plural(retitled, "document", "documents")} would mark{" "}
          {plural(citing, "other decision that cites", "other decisions that cite")} them “Source changed”.
        </p>
      )}
    </section>
  );
}

function Decisions({ blocks }: { blocks: SpeakerPreviewNamespace[] }) {
  const quoting = blocks.flatMap((b) => b.decisions_quoting);
  const naming = blocks.flatMap((b) => b.decisions_naming);
  const outside = blocks.reduce((n, b) => n + b.decisions_outside_scope, 0);
  const mentions = blocks.reduce((n, b) => n + b.mentions, 0);
  const kept = quoting.filter((q) => q.frozen).length;
  if (!quoting.length && !naming.length && !outside && !mentions) return null;
  return (
    <section className="space-y-1 text-sm">
      {quoting.length > 0 && (
        <p>
          {plural(quoting.length, "decision quotes", "decisions quote")} this person; an erasure would delete{" "}
          {quoting.length === 1 ? "it" : "them"}
          {kept > 0 ? `, ${kept.toLocaleString()} of them kept by a person` : ""}.
        </p>
      )}
      {outside > 0 && (
        <p>
          {plural(outside, "decision that quotes or names", "decisions that quote or name")} this person{" "}
          {outside === 1 ? "is" : "are"} in namespaces you don't administer: only an org admin's erasure can change{" "}
          {outside === 1 ? "it" : "them"}.
        </p>
      )}
      {naming.length > 0 && (
        <p>
          {plural(naming.length, "decision names", "decisions name")} this person without quoting them; an erasure keeps
          them unless asked to delete them too.
        </p>
      )}
      {mentions > 0 && (
        <p>
          {plural(mentions, "mention", "mentions")} by other speakers stay: an erasure never removes what others said.
        </p>
      )}
    </section>
  );
}
