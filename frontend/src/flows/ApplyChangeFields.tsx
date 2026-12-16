// The fields of the review's three changes of the ticked rows (a label, a lock or a
// lowered confidence): the choice among them, the chosen change's form, the block the
// form states for the request, and what Preview still needs of it.
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import { APPLY_MAX_TAGS, type MemoryApplyChange } from "../api";
import { ChoiceGroup } from "../components/ui";
import {
  AMOUNT_HINT,
  AMOUNT_LABEL,
  BAD_AMOUNT,
  BAD_FLOOR,
  CHANGE_LABEL,
  CHANGES,
  CONFIDENCE_LABEL,
  type ChangeAction,
  DEMOTE_BY,
  DEMOTE_NOTE,
  FLOOR_HINT,
  FLOOR_LABEL,
  LABEL_MODES,
  LASTS_LABEL,
  LOCK_FOR,
  LOCK_LASTS,
  LOCK_MODES,
  LOCK_NOTE,
  MODE_LABEL,
  NO_TAG,
  TAGS_LABEL,
  tooManyTags,
} from "../lib/bulkChangeWords";
import { type ApplyAction, EXPIRE_IN, HOUR } from "./ApplyRowsTable";

/** The three changes' fields. Each keeps what was typed while another change is chosen. */
export interface ChangeForm {
  /** The tags as typed, comma-separated. */
  tags: string;
  labelMode: (typeof LABEL_MODES)[number]["value"];
  lockMode: (typeof LOCK_MODES)[number]["value"];
  lockLasts: (typeof LOCK_LASTS)[number]["value"];
  /** How long the lock lasts, in seconds; sent only with "For". */
  lockTtl: number;
  demoteBy: (typeof DEMOTE_BY)[number]["value"];
  /** The two amounts and the floor as the text typed: each kind keeps its own amount. */
  factor: string;
  delta: string;
  floor: string;
}

/** The form a review opens with. The floor is the op's own default. */
export const CHANGE_START: ChangeForm = {
  tags: "",
  labelMode: "add",
  lockMode: "read_only",
  lockLasts: "unlocked",
  lockTtl: 24 * HOUR,
  demoteBy: "factor",
  factor: "0.5",
  delta: "0.1",
  floor: "0.05",
};

export const isChange = (action: ApplyAction): action is ChangeAction => CHANGES.some((c) => c.value === action);

/** The tags a label names: the text split on commas, trimmed, without blanks and repeats,
 *  in the order typed. */
export function tagsOf(text: string): string[] {
  return [
    ...new Set(
      text
        .split(",")
        .map((tag) => tag.trim())
        .filter(Boolean),
    ),
  ];
}

/** The amount of the chosen kind, as typed. */
const amountOf = (form: ChangeForm) => (form.demoteBy === "factor" ? form.factor : form.delta);

/** The text is a number from `least` to `most`. */
function inRange(text: string, least: number, most: number): boolean {
  const n = Number(text);
  return text.trim() !== "" && Number.isFinite(n) && n >= least && n <= most;
}

/** The block the request carries for a change; none for a delete or an expiry. A lowering
 *  by subtraction is sent as a negative delta, and the floor is always sent as shown. */
export function changeBlock(action: ApplyAction, form: ChangeForm): MemoryApplyChange {
  if (action === "label") return { label: { tags: tagsOf(form.tags), mode: form.labelMode } };
  if (action === "lock")
    return { lock: { mode: form.lockMode, ...(form.lockLasts === "for" ? { ttl_seconds: form.lockTtl } : {}) } };
  if (action !== "demote") return {};
  const floor = Number(form.floor);
  return {
    demote:
      form.demoteBy === "factor"
        ? { confidence_factor: Number(form.factor), floor }
        : { confidence_delta: -Number(form.delta), floor },
  };
}

/** What Preview still needs of a change, or null. A lock needs nothing but the reason. */
export function changeMissing(action: ApplyAction, form: ChangeForm): string | null {
  if (action === "label") {
    const tags = tagsOf(form.tags).length;
    return tags === 0 ? NO_TAG : tags > APPLY_MAX_TAGS ? tooManyTags(APPLY_MAX_TAGS) : null;
  }
  if (action !== "demote") return null;
  if (!inRange(amountOf(form), 0.01, 1)) return BAD_AMOUNT;
  return inRange(form.floor, 0, 1) ? null : BAD_FLOOR;
}

/** The choice among the three changes and the chosen one's fields. `locked` while a call
 *  is out: nothing here can be edited. */
export function ApplyChangeFields({
  id,
  action,
  form,
  locked,
  onAction,
  onEdit,
}: {
  /** The prefix of the fields' ids. */
  id: string;
  action: ChangeAction;
  form: ChangeForm;
  locked: boolean;
  onAction: (action: ChangeAction) => void;
  onEdit: (patch: Partial<ChangeForm>) => void;
}) {
  return (
    <>
      <ChoiceGroup label={CHANGE_LABEL} inline value={action} onChange={onAction} options={CHANGES} disabled={locked} />
      {action === "label" && (
        <>
          <TextField
            id={`${id}tags`}
            label={TAGS_LABEL}
            value={form.tags}
            onChange={(v) => onEdit({ tags: v })}
            readOnly={locked}
          />
          <ChoiceGroup
            label={MODE_LABEL}
            value={form.labelMode}
            onChange={(v) => onEdit({ labelMode: v })}
            options={LABEL_MODES}
            disabled={locked}
          />
        </>
      )}
      {action === "lock" && (
        <>
          <ChoiceGroup
            label={MODE_LABEL}
            value={form.lockMode}
            onChange={(v) => onEdit({ lockMode: v })}
            options={LOCK_MODES}
            disabled={locked}
          />
          <ChoiceGroup
            label={LASTS_LABEL}
            value={form.lockLasts}
            onChange={(v) => onEdit({ lockLasts: v })}
            options={LOCK_LASTS}
            disabled={locked}
          />
          {form.lockLasts === "for" && (
            <Select
              value={String(form.lockTtl)}
              onSelect={(v) => onEdit({ lockTtl: Number(v) })}
              disabled={locked}
              triggerProps={{ "aria-label": LOCK_FOR }}
            >
              {EXPIRE_IN.map((o) => (
                <Select.Item key={o.seconds} value={String(o.seconds)}>
                  {o.label}
                </Select.Item>
              ))}
            </Select>
          )}
          <p className="text-sm text-text-muted">{LOCK_NOTE}</p>
        </>
      )}
      {action === "demote" && (
        <>
          <ChoiceGroup
            label={CONFIDENCE_LABEL}
            value={form.demoteBy}
            onChange={(v) => onEdit({ demoteBy: v })}
            options={DEMOTE_BY}
            disabled={locked}
          />
          <div>
            <div className="max-w-48">
              <NumberField
                id={`${id}amount`}
                label={AMOUNT_LABEL}
                min="0.01"
                max="1"
                step="0.01"
                value={amountOf(form)}
                onChange={(v) => onEdit(form.demoteBy === "factor" ? { factor: v } : { delta: v })}
                disabled={locked}
                aria-describedby={`${id}amount-hint`}
              />
            </div>
            <p id={`${id}amount-hint`} className="mt-1 text-xs text-text-muted">
              {AMOUNT_HINT}
            </p>
          </div>
          <div>
            <div className="max-w-48">
              <NumberField
                id={`${id}floor`}
                label={FLOOR_LABEL}
                min="0"
                max="1"
                step="0.01"
                value={form.floor}
                onChange={(v) => onEdit({ floor: v })}
                disabled={locked}
                aria-describedby={`${id}floor-hint`}
              />
            </div>
            <p id={`${id}floor-hint`} className="mt-1 text-xs text-text-muted">
              {FLOOR_HINT}
            </p>
          </div>
          <p className="text-sm text-text-muted">{DEMOTE_NOTE}</p>
        </>
      )}
    </>
  );
}
