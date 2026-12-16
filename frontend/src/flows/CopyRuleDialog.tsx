// The copy rule dialog: Add stores a new rule, paused, and Revise replaces the conditions
// of the caller's own rule. The conditions are typed fields only. A rule keeps its name and
// its source for its whole life, so Revise shows both and changes neither.
import { useEffect, useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import { listMine } from "../api";
import { setCopyRule, type CopyRule, type CopyRuleConditions } from "../api/copyRules";
import { toast } from "../components/Toast";
import { Alert, fieldError } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import {
  COPY_RULES_ABSENT,
  EMPTY_FORM,
  LIMITS,
  REVISE_ENDS_SCHEDULE,
  RULE_ID,
  RULE_TYPES,
  formOf,
  sameConditions,
  scheduled,
  selects,
  toConditions,
  type ConditionsForm,
} from "../lib/copyRules";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { isCollectionName } from "../lib/namespace";
import { isOpAbsent } from "../lib/opAbsent";
import { useIdentity } from "../lib/state";
import { SelectionField } from "../views/admin/SuiteSelection";

/** The Type select's value for no type. */
const ANY_TYPE = "any";

/** The field a refusal is about, from the server's own words for it
 *  (`server/memory/app/copy_rules.py`; `CopyRuleDialog.test.tsx` reads them there): another
 *  person's rule holds the name, the caller cannot read the source, or the served-to
 *  condition cannot be checked while read receipts are off. Any other refusal is about the
 *  rule as a whole. */
export const REFUSED_FIELD = {
  name: "another person owns this copy rule",
  source: "cannot copy from it",
  served: "needs read receipts",
} as const;

function refusedField(e: unknown): keyof typeof REFUSED_FIELD | null {
  if (!(e instanceof ApiError)) return null;
  if (e.serverMessage.includes(REFUSED_FIELD.name)) return "name";
  if (e.serverMessage.includes(REFUSED_FIELD.served)) return "served";
  return e.serverMessage.includes(REFUSED_FIELD.source) ? "source" : null;
}

/** Whether `typed` is a whole number from 1 to `max`. */
const within = (typed: string, max: number): boolean =>
  /^\d+$/.test(typed) && Number(typed) >= 1 && Number(typed) <= max;

/** Why the last save stored nothing, on the field it is about. */
interface Refusal {
  field: keyof typeof REFUSED_FIELD | null;
  text: string;
}

export function CopyRuleDialog({
  rule,
  rules,
  onClose,
  onSaved,
}: {
  /** The rule to revise; null adds one. */
  rule: CopyRule | null;
  /** The namespace's listed rules: a new rule takes a name none of them has. */
  rules: readonly CopyRule[];
  onClose: () => void;
  /** The rule as the server stored it. */
  onSaved: (rule: CopyRule) => void;
}) {
  const identity = useIdentity();
  const id = useId();
  const [name, setName] = useState(rule?.rule_id ?? "");
  const [source, setSource] = useState(rule?.from_namespace ?? "");
  // Revise is offered only for a rule whose stored conditions the page could word, so
  // they are the typed ones.
  const [form, setForm] = useState<ConditionsForm>(() =>
    rule ? formOf(rule.conditions as CopyRuleConditions) : EMPTY_FORM,
  );
  // The namespaces a new rule may read; null until they are read.
  const [sources, setSources] = useState<string[] | null>(null);
  // Why they could not be read: said under From, never as a caller with none to read.
  const [sourcesError, setSourcesError] = useState<string | null>(null);
  // Errors about what is missing show from the first Save on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const set = (patch: Partial<ConditionsForm>) => setForm((was) => ({ ...was, ...patch }));

  // A new rule reads a namespace the caller can read: never this one, and never a
  // collection. The server decides whether the source may be read.
  const adding = rule === null;
  useEffect(() => {
    if (!adding) return;
    let live = true;
    listMine(identity.org)
      .then((rows) =>
        rows
          .filter(
            (r) =>
              r.status !== "pending" &&
              r.namespace !== identity.namespace &&
              r.kind !== "collection" &&
              r.kind !== "personal" &&
              !isCollectionName(r.namespace),
          )
          .map((r) => r.namespace),
      )
      .then(
        (names) => {
          if (live) setSources(names);
        },
        (e: unknown) => {
          if (live) setSourcesError(humanizeError(e, { read: true }));
        },
      );
    return () => {
      live = false;
    };
  }, [adding, identity.org, identity.namespace]);

  const conditions = toConditions(form);
  const days = form.days.trim();
  // The name is checked as it is typed.
  const nameError = !adding
    ? null
    : name === ""
      ? checked && "Enter a name."
      : !RULE_ID.test(name)
        ? "Use lower-case letters, digits, _ and -, starting with a letter or a digit, at most 64 characters."
        : rules.some((r) => r.rule_id === name) && "This namespace already has a rule with this name.";
  const sourceError = adding && checked && source === "" && "Choose the namespace to read.";
  const daysError =
    days !== "" &&
    !(/^\d+$/.test(days) && Number(days) >= 1 && Number(days) <= LIMITS.days) &&
    `Enter a whole number of days from 1 to ${fmtInt(LIMITS.days)}.`;
  // Served-to takes its two numbers together: one alone states no condition.
  const readers = form.servedReaders.trim();
  const servedDays = form.servedDays.trim();
  const servedError =
    (readers === "") !== (servedDays === "")
      ? "Give both numbers, or leave both empty."
      : readers !== "" &&
        !(within(readers, LIMITS.readers) && within(servedDays, LIMITS.servedDays)) &&
        `Enter 1 to ${fmtInt(LIMITS.readers)} readers and 1 to ${fmtInt(LIMITS.servedDays)} days.`;
  // The second number is missing until it is typed, so that is said from the first Save
  // on; a number out of range is said as it is typed.
  const servedHalf = (readers === "") !== (servedDays === "");
  const servedShown = servedHalf ? checked && servedError : servedError;
  const groupError = !selects(conditions)
    ? "Choose at least one of type, key, tags, pinned or verified."
    : Math.max(form.tagsAll.length, form.tagsAny.length) > LIMITS.tags
      ? `A rule takes at most ${fmtInt(LIMITS.tags)} tags in each list.`
      : null;
  // Changed conditions are a new revision; the same ones keep the rule's.
  const revises = rule !== null && !sameConditions(conditions, rule.conditions);

  const save = async () => {
    setChecked(true);
    if (busy || name === "" || source === "" || nameError || daysError || servedError || groupError) return;
    setBusy(true);
    setRefusal(null);
    try {
      // A new rule is saved paused; a revised one keeps the state it has.
      const answer = await setCopyRule(identity, {
        rule_id: name,
        from_namespace: source,
        conditions,
        enabled: rule?.enabled ?? false,
      });
      if (adding) toast("Saved paused. Enable it when you are ready to run it.");
      else if (answer.revised) toast(`${name} saved at revision ${fmtInt(answer.rule.revision)}`);
      else toast(`${name} is unchanged`, "info");
      onSaved(answer.rule);
    } catch (e) {
      setRefusal(
        isOpAbsent(e) ? { field: null, text: COPY_RULES_ABSENT } : { field: refusedField(e), text: humanizeError(e) },
      );
    } finally {
      setBusy(false);
    }
  };

  const refused = (field: Refusal["field"]) => (refusal?.field === field ? refusal.text : null);
  // A failed read first: with nothing to choose, asking for a choice would say the wrong thing.
  const sourceProblem = sourcesError || sourceError || refused("source");
  const types = form.type && !RULE_TYPES.some((t) => t === form.type) ? [...RULE_TYPES, form.type] : RULE_TYPES;

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={adding ? "Add copy rule" : "Revise copy rule"}
      className="w-full max-w-[640px]"
    >
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <TextField
          id={`${id}name`}
          label="Name"
          value={name}
          onChange={(v) => {
            setName(v);
            setRefusal(null);
          }}
          readOnly={!adding}
          placeholder="runbooks"
          {...fieldError(`${id}name-error`, nameError || refused("name"))}
        />
        {adding ? (
          <Select
            id={`${id}source`}
            label="From"
            value={source || undefined}
            onSelect={(v) => {
              setSource(v);
              setRefusal(null);
            }}
            disabled={sources === null}
            placeholder={
              sourcesError
                ? "Couldn't load namespaces"
                : sources === null
                  ? "Loading namespaces"
                  : sources.length === 0
                    ? "No other namespace you can read"
                    : "Select a namespace…"
            }
            error={sourceProblem ? <span id={`${id}source-error`}>{sourceProblem}</span> : undefined}
            triggerProps={sourceProblem ? { "aria-invalid": true, "aria-describedby": `${id}source-error` } : undefined}
          >
            {(sources ?? []).map((n) => (
              <Select.Item key={n} value={n}>
                {n}
              </Select.Item>
            ))}
          </Select>
        ) : (
          <div>
            <TextField
              id={`${id}source`}
              label="From"
              value={source}
              onChange={() => undefined}
              readOnly
              aria-describedby={`${id}source-hint${refused("source") ? ` ${id}source-error` : ""}`}
              error={refused("source") ? <span id={`${id}source-error`}>{refused("source")}</span> : undefined}
            />
            <p id={`${id}source-hint`} className="mt-1 text-xs text-text-muted">
              A rule keeps its source. To read another namespace, add another rule.
            </p>
          </div>
        )}
        <fieldset className="m-0 min-w-0 space-y-3 border-0 p-0">
          <legend className="mb-1 p-0 text-sm font-semibold">Conditions</legend>
          <p className="m-0 text-xs text-text-muted">A memory is selected when it meets every condition set here.</p>
          {/* A schedule is consented to for one revision: changed conditions end it. */}
          {rule !== null && scheduled(rule) && <p className="m-0 text-xs text-text-muted">{REVISE_ENDS_SCHEDULE}</p>}
          <Select
            id={`${id}type`}
            label="Type"
            value={form.type || ANY_TYPE}
            onSelect={(v) => set({ type: v === ANY_TYPE ? "" : v })}
          >
            <Select.Item value={ANY_TYPE}>Any type</Select.Item>
            {types.map((t) => (
              <Select.Item key={t} value={t}>
                {t}
              </Select.Item>
            ))}
          </Select>
          <TextField
            id={`${id}prefix`}
            label="Key starts with"
            value={form.keyPrefix}
            onChange={(v) => set({ keyPrefix: v })}
            maxLength={LIMITS.text}
            className="font-mono"
            placeholder="runbooks/"
          />
          <SelectionField
            label="Has all of these tags"
            addLabel="Add a tag it must have"
            one="tag"
            max={LIMITS.text}
            names={form.tagsAll}
            onAdd={(tag) => set({ tagsAll: [...form.tagsAll.filter((t) => t !== tag), tag] })}
            onRemove={(tag) => set({ tagsAll: form.tagsAll.filter((t) => t !== tag) })}
          />
          <SelectionField
            label="Has any of these tags"
            addLabel="Add a tag it may have"
            one="tag"
            max={LIMITS.text}
            names={form.tagsAny}
            onAdd={(tag) => set({ tagsAny: [...form.tagsAny.filter((t) => t !== tag), tag] })}
            onRemove={(tag) => set({ tagsAny: form.tagsAny.filter((t) => t !== tag) })}
          />
          <Checkbox label="Pinned only" checked={form.pinned} onCheckedChange={(c) => set({ pinned: c === true })} />
          <Checkbox
            label="Verified by another person only"
            checked={form.verified}
            onCheckedChange={(c) => set({ verified: c === true })}
          />
          <NumberField
            id={`${id}days`}
            label="Updated in the last (days)"
            value={form.days}
            onChange={(v) => set({ days: v })}
            min={1}
            max={LIMITS.days}
            step={1}
            {...fieldError(`${id}days-error`, daysError)}
          />
          <TextField
            id={`${id}agent`}
            label="From agent"
            value={form.agent}
            onChange={(v) => set({ agent: v })}
            maxLength={LIMITS.text}
          />
          <div className="grid grid-cols-2 gap-3">
            <NumberField
              id={`${id}served-readers`}
              label="Served to at least (readers)"
              value={form.servedReaders}
              onChange={(v) => {
                set({ servedReaders: v });
                setRefusal(null);
              }}
              min={1}
              max={LIMITS.readers}
              step={1}
              {...fieldError(`${id}served-error`, servedShown || refused("served"))}
            />
            <NumberField
              id={`${id}served-days`}
              label="in the last (days)"
              value={form.servedDays}
              onChange={(v) => {
                set({ servedDays: v });
                setRefusal(null);
              }}
              min={1}
              max={LIMITS.servedDays}
              step={1}
              aria-invalid={servedShown || refused("served") ? true : undefined}
              aria-describedby={servedShown || refused("served") ? `${id}served-error` : undefined}
            />
          </div>
          {checked && groupError && <Alert role="alert" state="danger" text={groupError} />}
        </fieldset>
        {revises && !groupError && (
          <p role="status" className="m-0 text-sm text-text-muted">
            Saving raises the rule to revision {fmtInt((rule?.revision ?? 0) + 1)}.
          </p>
        )}
        {refused(null) && <Alert role="alert" state="danger" text={refused(null) ?? ""} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" loading={busy}>
            {adding ? "Add copy rule" : "Save changes"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
