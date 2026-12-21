/**
 * Privacy and retention…'s Exclusion rules section, for a namespace admin: every active rule
 * of the source with its Remove…, which counts what comes back before the typed confirm,
 * and Add a rule, previewed before it is saved and confirmed with the source's name when it
 * deletes stored items. A rule's change and its removal go through
 * `knowledge.source.set_rules` alone.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { Title } from "@clickhouse/click-ui/Title";
import { setSourceRules, type SetRulesResult } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { Alert, Loading, SectionHeading } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import {
  letBackInRuleConfirm,
  retentionNotReady,
  ruleLabel,
  type KnowledgeSourceDetail,
  type RuleOut,
} from "../lib/knowledgeSources";
import {
  AUTHOR_BY,
  type AuthorBy,
  isPreviewStale,
  MEMBER_BY,
  type MemberBy,
  NOTE_CHARS,
  occurrenceWindow,
  previewLines,
  removeRuleLine,
  returnsAtNextSync,
  returnsNowLine,
  RULE_CHOICES,
  RULE_WORDS,
  ruleAddedToast,
  rulesErrorLine,
  rulesInOrder,
  ruleDeleteLines,
  ruleRemovalLine,
  ruleRowLine,
  ruleRowTail,
  type RuleInput,
  type RuleKind,
} from "../lib/sourceRules";
import { RuleSamples } from "./RuleSamples";
import { ErrorNote } from "./TaskDialogFrame";

/** The add form as typed. */
interface Fields {
  text: string;
  attendee: string;
  meetingId: string;
  date: string;
  timezone: string;
  thread: string;
  /** How a Slack participant rule names the person; "" until picked, read from `attendee`. */
  by: MemberBy | "";
  /** Who an author rule matches; `author` is the account's ID. */
  authorBy: AuthorBy;
  author: string;
  container: string;
  chars: string;
  note: string;
}

function emptyFields(): Fields {
  return {
    text: "",
    attendee: "",
    meetingId: "",
    date: "",
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
    thread: "",
    by: "",
    authorBy: "account",
    author: "",
    container: "",
    chars: "",
    note: "",
  };
}

/** A Slack member ID: U or W, then capitals and digits, at least one a digit. */
const MEMBER_ID = /^[UW](?=[A-Z0-9]*\d)[A-Z0-9]{8,}$/;

/** How a typed person reads until one is picked: with an "@" an email, a member ID's shape
 *  a member ID, anything else a name. */
export function memberBy(who: string): MemberBy {
  if (who.includes("@")) return "email";
  return MEMBER_ID.test(who) ? "slack_user_id" : "speaker_name";
}

/** The rule the form asks for; null until its value is complete. An attendee with an "@"
 *  is an email, anything else a name as shown; on a Slack source the person picks email,
 *  member ID or name, preset from what they typed. A thread is its link, which the server
 *  parses. An author is one account's ID or any bot; a length is 1 to 1,000,000 characters,
 *  sent as typed digits. */
export function ruleOf(kind: RuleKind | "", f: Fields, source = ""): RuleInput | null {
  const note = f.note.trim() ? { note: f.note.trim() } : {};
  const meeting = f.meetingId.replace(/\s+/g, "");
  switch (kind) {
    case "title_contains": {
      const text = f.text.trim();
      return text.length >= 3 && text.length <= 64 ? { kind, value: { text }, ...note } : null;
    }
    case "participant": {
      const who = f.attendee.trim();
      if (!who) return null;
      const by = source === "slack" ? f.by || memberBy(who) : who.includes("@") ? "email" : "speaker_name";
      return { kind, value: { [by]: who }, ...note };
    }
    case "thread": {
      const link = f.thread.trim();
      return link.startsWith("https://") ? { kind, value: { permalink: link }, ...note } : null;
    }
    case "meeting":
      return /^\d{9,12}$/.test(meeting) ? { kind, value: { meeting_id: meeting }, ...note } : null;
    case "occurrence":
      if (!/^\d{9,12}$/.test(meeting) || !occurrenceWindow(f.date.trim(), f.timezone.trim())) return null;
      return { kind, value: { meeting_id: meeting, date: f.date.trim(), timezone: f.timezone.trim() }, ...note };
    case "author": {
      if (f.authorBy === "non_human") return { kind, value: { non_human: "true" }, ...note };
      const author = f.author.trim();
      return author && !/\s/.test(author) && !author.startsWith("*")
        ? { kind, value: { author_id: author }, ...note }
        : null;
    }
    case "container": {
      const container = f.container.trim();
      return container ? { kind, value: { container_id: container }, ...note } : null;
    }
    case "min_length": {
      const chars = f.chars.trim();
      const n = Number(chars);
      return /^\d+$/.test(chars) && n >= 1 && n <= 1_000_000 ? { kind, value: { chars }, ...note } : null;
    }
  }
  return null;
}

type Step =
  | { kind: "list" }
  | { kind: "form" }
  | { kind: "counting" }
  | { kind: "preview"; rule: RuleInput; out: SetRulesResult; stale: boolean }
  | { kind: "removing"; rules: RuleOut[]; out: SetRulesResult };

export function SourceRulesSection({
  org,
  namespace,
  detail,
  openAt,
  onWritten,
  children,
}: {
  org: string;
  namespace: string;
  /** The source as inspect answered an admin: `rules` holds its active rules. */
  detail: KnowledgeSourceDetail & { rules: RuleOut[] };
  /** Opened from a rule's Open the rule: that rule's Remove… takes the focus; an id no
   *  longer listed, or "", the section's heading. */
  openAt?: { rule: string };
  /** The server took a change: the source is read again. */
  onWritten: () => void;
  /** The section's last fields: a Slack source's opt-out reaction. */
  children?: ReactNode;
}) {
  const { name, kind } = detail;
  const id = { org, namespace };
  const mounted = useMounted();
  const headingId = useId();
  const stepId = useId();
  const [step, setStep] = useState<Step>({ kind: "list" });
  const [choice, setChoice] = useState<RuleKind | "">("");
  const [fields, setFields] = useState<Fields>(emptyFields);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const removeButtons = useRef(new Map<string, HTMLButtonElement>());
  const rules = rulesInOrder(detail.rules);
  const unreadable = rules.filter((r) => r.kind === "unreadable");
  const choices = RULE_CHOICES[kind];

  // Open the rule: its Remove… takes the focus once the rows are drawn.
  const opened = useRef(false);
  useEffect(() => {
    if (!openAt || opened.current) return;
    opened.current = true;
    const button = openAt.rule ? removeButtons.current.get(openAt.rule) : undefined;
    const target = button ?? document.getElementById(headingId);
    target?.scrollIntoView?.({ block: "nearest" });
    target?.focus();
  }, [openAt, headingId]);

  // A new step takes the focus to what replaced the button that was pressed.
  const moved = useRef(false);
  useEffect(() => {
    if (!moved.current) return;
    moved.current = false;
    document.getElementById(stepId)?.focus();
  }, [step, stepId]);
  const go = (next: Step) => {
    moved.current = true;
    setTyped("");
    setStep(next);
  };
  const back = () => {
    setError(null);
    go({ kind: "list" });
  };

  const preview = async (rule: RuleInput, stale = false) => {
    setError(null);
    go({ kind: "counting" });
    try {
      const out = await setSourceRules(id, name, { add: [rule], dry_run: true });
      if (mounted.current) go({ kind: "preview", rule, out, stale });
    } catch (e) {
      if (!mounted.current) return;
      setError(rulesErrorLine(e, kind));
      go({ kind: "form" });
    }
  };

  const add = async (rule: RuleInput, out: SetRulesResult) => {
    setBusy(true);
    setError(null);
    const would = out.would_delete;
    try {
      const done = await setSourceRules(
        id,
        name,
        would ? { add: [rule], confirm: typed.trim(), preview_sha256: would.preview_sha256 } : { add: [rule] },
      );
      if (!mounted.current) return;
      toast(ruleAddedToast(name, done.pending_changes, rule.kind), "ok");
      onWritten();
    } catch (e) {
      if (!mounted.current) return;
      // The stored items moved since the preview, or a rule that matched nothing now
      // matches: a new preview shows them.
      const stale = isPreviewStale(e);
      const asks = e instanceof ApiError && e.code === "CONFIRM_REQUIRED" && !would;
      if (stale || asks) void preview(rule, true);
      else setError(rulesErrorLine(e, kind));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const startRemoval = async (chosen: RuleOut[]) => {
    setError(null);
    go({ kind: "counting" });
    try {
      const out = await setSourceRules(id, name, { remove: chosen.map((r) => r.rule_id), dry_run: true });
      if (mounted.current) go({ kind: "removing", rules: chosen, out });
    } catch (e) {
      if (!mounted.current) return;
      setError(rulesErrorLine(e, kind));
      go({ kind: "list" });
    }
  };

  const remove = async (chosen: RuleOut[]) => {
    setBusy(true);
    setError(null);
    try {
      const out = await setSourceRules(id, name, { remove: chosen.map((r) => r.rule_id), confirm: typed.trim() });
      if (!mounted.current) return;
      toast(out.removed || `Removed the exclusion rule from ${name}.`, "ok");
      onWritten();
    } catch (e) {
      if (mounted.current) setError(rulesErrorLine(e, kind));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const typedName = (
    <TextField
      label={
        <>
          Type <span className="font-mono">{name}</span> to confirm
        </>
      }
      value={typed}
      autoComplete="off"
      onChange={setTyped}
    />
  );
  const actions = (children: ReactNode) => <div className="flex flex-wrap justify-end gap-2">{children}</div>;
  const cancel = (
    <Button type="secondary" htmlType="button" disabled={busy} onClick={back}>
      Cancel
    </Button>
  );

  let body: ReactNode;
  switch (step.kind) {
    case "counting":
      body = (
        <div id={stepId} tabIndex={-1}>
          <Loading label="Counting what this rule matches" />
        </div>
      );
      break;
    case "form": {
      const rule = ruleOf(choice, fields, kind);
      body = (
        <div className="space-y-3">
          <Title type="h4" size="sm" id={stepId} tabIndex={-1}>
            {RULE_WORDS.addRule}
          </Title>
          <ChoiceGroup
            label="Rule"
            value={choice}
            onChange={(v) => {
              setError(null);
              setChoice(v);
            }}
            options={(choices ?? []).map((c) => ({ value: c.kind, label: c.label }))}
          />
          {choice && <RuleFields kind={choice} source={kind} fields={fields} onFields={setFields} />}
          {actions(
            <>
              {cancel}
              <Button type="primary" htmlType="button" disabled={!rule} onClick={() => rule && void preview(rule)}>
                {RULE_WORDS.preview}
              </Button>
            </>,
          )}
        </div>
      );
      break;
    }
    case "preview":
      body = (
        <PreviewStep
          step={step}
          stepId={stepId}
          kind={kind}
          name={name}
          typedName={typedName}
          busy={busy}
          typed={typed}
          cancel={cancel}
          onAdd={() => void add(step.rule, step.out)}
        />
      );
      break;
    case "removing":
      body = (
        <RemovalStep
          step={step}
          stepId={stepId}
          kind={kind}
          name={name}
          typedName={typedName}
          busy={busy}
          typed={typed}
          cancel={cancel}
          onRemove={() => void remove(step.rules)}
        />
      );
      break;
    case "list":
      body = (
        <div className="space-y-3">
          {unreadable.length > 0 ? (
            <div className="space-y-2">
              <Alert state="warning" text={RULE_WORDS.unreadable} />
              <Button type="secondary" htmlType="button" onClick={() => void startRemoval(unreadable)}>
                {RULE_WORDS.removeUnreadable}
              </Button>
            </div>
          ) : (
            detail.sync.reason === "exclusion_rules_unreadable" && (
              <Alert state="warning" text={RULE_WORDS.rulesUnread} />
            )
          )}
          {rules.length === 0 ? (
            <p className="text-sm text-text-muted">{RULE_WORDS.empty}</p>
          ) : (
            <ul className="divide-y divide-border">
              {rules.map((r) => (
                <li key={r.rule_id} className="flex items-start gap-2 py-1.5 text-sm" data-rule={r.rule_id}>
                  <div className="min-w-0 flex-1">
                    <p className="break-words">
                      {r.kind === "document" && !r.note ? (
                        // A rule added from the CLI may have no note: its address, in mono.
                        <>
                          One document: <span className="font-mono break-all">{ruleLabel(r)}</span>
                          {ruleRowTail(r)}
                        </>
                      ) : (
                        ruleRowLine(r)
                      )}
                    </p>
                    {r.kind !== "document" && r.kind !== "unreadable" && (
                      <p className="text-xs text-text-muted">{ruleRemovalLine(r, kind)}</p>
                    )}
                  </div>
                  <Button
                    ref={(el: HTMLButtonElement | null) => {
                      if (el) removeButtons.current.set(r.rule_id, el);
                      else removeButtons.current.delete(r.rule_id);
                    }}
                    type="secondary"
                    htmlType="button"
                    className="shrink-0"
                    aria-label={`Remove rule ${r.rule_id}: ${ruleLabel(r)}`}
                    onClick={() => void startRemoval([r])}
                  >
                    {RULE_WORDS.remove}
                  </Button>
                </li>
              ))}
            </ul>
          )}
          {choices ? (
            actions(
              <Button
                type="secondary"
                htmlType="button"
                onClick={() => {
                  setError(null);
                  setChoice(choices.length === 1 ? choices[0]!.kind : "");
                  setFields(emptyFields());
                  go({ kind: "form" });
                }}
              >
                {RULE_WORDS.addRule}
              </Button>,
            )
          ) : (
            <p className="text-xs text-text-muted">{retentionNotReady(kind)}</p>
          )}
        </div>
      );
      break;
  }

  return (
    <section className="space-y-3">
      <SectionHeading label={RULE_WORDS.heading} level={3} id={headingId} focusable />
      {body}
      {error && <ErrorNote>{error}</ErrorNote>}
      {children}
    </section>
  );
}

/** The fields of one rule kind, worded for the source's kind. */
function RuleFields({
  kind,
  source,
  fields,
  onFields,
}: {
  kind: RuleKind;
  source: string;
  fields: Fields;
  onFields: (f: Fields) => void;
}) {
  const slack = source === "slack";
  const hintId = useId();
  const noteId = useId();
  const set = (patch: Partial<Fields>) => onFields({ ...fields, ...patch });
  const window = kind === "occurrence" ? occurrenceWindow(fields.date.trim(), fields.timezone.trim()) : "";
  return (
    <div className="space-y-3">
      {kind === "title_contains" && (
        <div>
          <TextField
            label={slack ? RULE_WORDS.firstMessage : "Title contains"}
            value={fields.text}
            maxLength={64}
            onChange={(v) => set({ text: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {slack ? RULE_WORDS.firstMessageHelp : RULE_WORDS.titleHelp}
          </p>
        </div>
      )}
      {kind === "participant" && (
        <div>
          <TextField
            label={slack ? RULE_WORDS.member : "Attendee's email or name"}
            value={fields.attendee}
            onChange={(v) => set({ attendee: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {slack ? RULE_WORDS.memberHelp : RULE_WORDS.attendeeHelp}
          </p>
          {slack && (
            <div className="mt-2">
              <ChoiceGroup
                label={RULE_WORDS.matchBy}
                inline
                value={fields.by || memberBy(fields.attendee.trim())}
                onChange={(v) => set({ by: v })}
                options={MEMBER_BY}
              />
            </div>
          )}
        </div>
      )}
      {kind === "thread" && (
        <div>
          <TextField
            label={RULE_WORDS.threadLink}
            value={fields.thread}
            placeholder="https://acme.slack.com/archives/C0123ABCD/p1733234567000100"
            onChange={(v) => set({ thread: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {RULE_WORDS.threadHelp}
          </p>
        </div>
      )}
      {(kind === "meeting" || kind === "occurrence") && (
        <div>
          <TextField
            label="Meeting ID"
            value={fields.meetingId}
            inputMode="numeric"
            onChange={(v) => set({ meetingId: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {RULE_WORDS.meetingIdHelp}
          </p>
        </div>
      )}
      {kind === "author" && (
        <div>
          <ChoiceGroup
            label={RULE_WORDS.authorBy}
            inline
            value={fields.authorBy}
            onChange={(v) => set({ authorBy: v })}
            options={AUTHOR_BY}
          />
          {fields.authorBy === "account" && (
            <div className="mt-2">
              <TextField
                label={RULE_WORDS.author}
                value={fields.author}
                placeholder="U0123ABCD"
                onChange={(v) => set({ author: v })}
                aria-describedby={hintId}
              />
              <p id={hintId} className="mt-1 text-xs text-text-muted">
                {RULE_WORDS.authorHelp}
              </p>
            </div>
          )}
        </div>
      )}
      {kind === "container" && (
        <div>
          <TextField
            label={RULE_WORDS.channel}
            value={fields.container}
            placeholder="C0123ABCD"
            onChange={(v) => set({ container: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {RULE_WORDS.channelHelp}
          </p>
        </div>
      )}
      {kind === "min_length" && (
        <div>
          <TextField
            label={RULE_WORDS.minLength}
            value={fields.chars}
            inputMode="numeric"
            placeholder="200"
            onChange={(v) => set({ chars: v })}
            aria-describedby={hintId}
          />
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {RULE_WORDS.minLengthHelp}
          </p>
        </div>
      )}
      {kind === "occurrence" && (
        <>
          <TextField
            label="Date (YYYY-MM-DD)"
            value={fields.date}
            placeholder="2026-12-20"
            onChange={(v) => set({ date: v })}
          />
          <TextField label="Time zone" value={fields.timezone} onChange={(v) => set({ timezone: v })} />
          {window && <p className="text-xs text-text-muted">The day reads {window}.</p>}
        </>
      )}
      <div>
        <TextField
          label="Note (optional)"
          value={fields.note}
          maxLength={NOTE_CHARS}
          onChange={(v) => set({ note: v })}
          aria-describedby={noteId}
        />
        <p id={noteId} className="mt-1 text-xs text-text-muted">
          {RULE_WORDS.noteHelp}
        </p>
      </div>
    </div>
  );
}

/** An added rule's dry run: what it matches, then Add rule, or its typed confirm when it
 *  deletes stored items. */
function PreviewStep({
  step,
  stepId,
  kind,
  name,
  typedName,
  typed,
  busy,
  cancel,
  onAdd,
}: {
  step: Extract<Step, { kind: "preview" }>;
  stepId: string;
  kind: string;
  name: string;
  typedName: ReactNode;
  typed: string;
  busy: boolean;
  cancel: ReactNode;
  onAdd: () => void;
}) {
  const { out, rule } = step;
  const first = out.previews[0];
  const would = out.would_delete;
  const repeats = !!first?.rule_id && !would;
  return (
    <div className="space-y-3">
      {would ? (
        <Title type="h4" size="sm" id={stepId} tabIndex={-1} className="wrap-anywhere">
          Add this exclusion rule to <span className="font-mono">{name}</span>?
        </Title>
      ) : (
        <Title type="h4" size="sm" id={stepId} tabIndex={-1} className="wrap-anywhere">
          {ruleLabel(rule)}
        </Title>
      )}
      {step.stale && <Alert state="warning" text={RULE_WORDS.stale} />}
      {first &&
        previewLines(first, kind, rule).map((line) => (
          <p key={line} className="text-sm">
            {line}
          </p>
        ))}
      {!!first?.sample.length && <RuleSamples samples={first.sample} />}
      {would &&
        ruleDeleteLines(would, out.previews).map((line) => (
          <p key={line} className="text-sm">
            {line}
          </p>
        ))}
      {would && typedName}
      <div className="flex flex-wrap justify-end gap-2">
        {cancel}
        {!repeats &&
          (would ? (
            <Button type="danger" htmlType="button" loading={busy} disabled={typed.trim() !== name} onClick={onAdd}>
              {RULE_WORDS.deleteAndAdd}
            </Button>
          ) : (
            <Button type="primary" htmlType="button" loading={busy} onClick={onAdd}>
              {RULE_WORDS.add}
            </Button>
          ))}
      </div>
    </div>
  );
}

/** A removal's confirm: what comes back now and from the next sync, then the typed name. A
 *  document rule's asks to let its document back in. */
function RemovalStep({
  step,
  stepId,
  kind,
  name,
  typedName,
  typed,
  busy,
  cancel,
  onRemove,
}: {
  step: Extract<Step, { kind: "removing" }>;
  stepId: string;
  kind: string;
  name: string;
  typedName: ReactNode;
  typed: string;
  busy: boolean;
  cancel: ReactNode;
  onRemove: () => void;
}) {
  const { out, rules } = step;
  const only = rules.length === 1 ? rules[0] : undefined;
  let title: ReactNode;
  let lines: string[];
  let label: string;
  if (only?.kind === "document") {
    const asked = letBackInRuleConfirm(ruleLabel(only), name, kind);
    title = asked.title;
    lines = [asked.message];
    label = asked.confirmLabel;
  } else if (only && only.kind !== "unreadable") {
    title = RULE_WORDS.removeTitle;
    lines = [removeRuleLine(only, kind), returnsNowLine(out.returns_now, out.returns_now_exact, kind)];
    label = RULE_WORDS.removeRule;
  } else {
    title = RULE_WORDS.removeUnreadableConfirm;
    lines = [returnsAtNextSync(out.returns_now, out.returns_now_exact)];
    label = only ? RULE_WORDS.removeRule : RULE_WORDS.removeUnreadable;
  }
  return (
    <div className="space-y-3">
      <Title type="h4" size="sm" id={stepId} tabIndex={-1} className="wrap-anywhere">
        {title}
      </Title>
      {lines.filter(Boolean).map((line) => (
        <p key={line} className="text-sm">
          {line}
        </p>
      ))}
      {typedName}
      <div className="flex flex-wrap justify-end gap-2">
        {cancel}
        <Button type="primary" htmlType="button" loading={busy} disabled={typed.trim() !== name} onClick={onRemove}>
          {label}
        </Button>
      </div>
    </div>
  );
}
