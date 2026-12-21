/**
 * The Orgs page's limits: each org's memories, documents and repository limits beside what
 * it holds, read from `/v1/admin/tenant_quota.list`, and the dialog that sets or clears an
 * org's own limit (docs/architecture/org-quotas.md, "Orgs page").
 */
import { useCallback, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { listQuotas, setQuota, type QuotaList, type QuotaStanding, type QuotaUnit } from "../../api/orgs";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { toastError } from "../../components/Toast";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { fieldError } from "../../components/ui/fieldError";
import { Alert } from "../../components/ui";

const UNIT_WORDS: Record<QuotaUnit, string> = {
  memories: "Memories",
  documents: "Documents",
  code_repos: "Repositories",
};
// The largest limit the server takes.
const MAX_LIMIT = 2 ** 53;

export const NO_COUNTED_LIMITS =
  "Org memory and document limits need the Postgres memory authority; none holds on this deployment.";

export interface OrgLimits {
  authority: QuotaList["authority"];
  nearRatio: number;
  /** Each org read, by name, with its three units. */
  orgs: Record<string, QuotaStanding[]>;
}

/** The server refuses the read (403) or does not serve it (404, an older build): the
 *  page shows no limits and no control for them. */
function withheld(e: unknown): boolean {
  return e instanceof ApiError && (e.status === 403 || e.status === 404);
}

/**
 * The limits of the orgs the page lists: null until the first answer, "hidden" once the
 * server withholds them. `read` asks for the named orgs (one page of `org.list`) and merges
 * the answer by org name, whichever read finishes first: a row reads only its own org, and
 * the caller's `signal` drops a read for a list it replaced.
 */
export function useOrgLimits() {
  const [limits, setLimits] = useState<OrgLimits | "hidden" | null>(null);
  const read = useCallback((names: string[], signal?: AbortSignal) => {
    if (names.length === 0) return;
    listQuotas(names, signal)
      .then((answer) =>
        setLimits((cur) => ({
          authority: answer.authority,
          nearRatio: answer.near_ratio,
          orgs: {
            ...(cur === null || cur === "hidden" ? {} : cur.orgs),
            ...Object.fromEntries(answer.orgs.map((o) => [o.org, o.units])),
          },
        })),
      )
      .catch((e) => {
        if (signal?.aborted) return;
        if (withheld(e)) setLimits("hidden");
        else toastError("Reading the org limits failed", e, { read: true });
      });
  }, []);
  return { limits, read };
}

/** The state a share puts a limit in: words, never colour alone. */
function limitState(s: QuotaStanding, nearRatio: number): "at limit" | "near limit" | null {
  if (s.usage === null || s.limit <= 0) return null;
  if (s.usage >= s.limit) return "at limit";
  return (s.ratio ?? 0) >= nearRatio ? "near limit" : null;
}

function LimitFigure({ standing: s, nearRatio }: { standing: QuotaStanding; nearRatio: number }) {
  if (s.limit <= 0) return <span>{s.unit === "code_repos" ? "none allowed" : "no limit"}</span>;
  if (s.usage === null)
    return (
      <span>
        {s.usage_unread ? "usage unavailable" : "usage not counted yet"}, limit {s.limit.toLocaleString()}
      </span>
    );
  const figure = `${s.usage.toLocaleString()} / ${s.limit.toLocaleString()} (${Math.floor((s.usage * 100) / s.limit)}%)`;
  const state = limitState(s, nearRatio);
  if (state === null) return <span>{figure}</span>;
  return (
    <span className="inline-flex items-center gap-1">
      {`${figure} `}
      <Icon
        name={state === "at limit" ? "cross" : "warning"}
        size="xs"
        color={state === "at limit" ? "var(--color-danger)" : "var(--color-warn)"}
        aria-hidden="true"
      />
      {state}
    </span>
  );
}

/** One org's limits that hold on this deployment, a line per unit. */
export function LimitsCell({ units, nearRatio }: { units: QuotaStanding[] | undefined; nearRatio: number }) {
  const shown = (units ?? []).filter((u) => u.enforced);
  if (shown.length === 0) return <span>—</span>;
  return (
    <ul className="space-y-0.5 text-xs">
      {shown.map((u) => (
        <li key={u.unit}>
          <span className="text-text-muted">{UNIT_WORDS[u.unit]}</span>{" "}
          <LimitFigure standing={u} nearRatio={nearRatio} />
        </li>
      ))}
    </ul>
  );
}

/** Set or clear one org's own limit in a unit that holds here. */
export function LimitDialog({
  org,
  units,
  onClose,
  onSaved,
}: {
  org: string;
  units: QuotaStanding[];
  onClose: () => void;
  onSaved: (message: string) => void;
}) {
  const offered = units.filter((u) => u.enforced);
  const [unit, setUnit] = useState<QuotaUnit>(offered[0]?.unit ?? "code_repos");
  const standing = offered.find((u) => u.unit === unit);
  const [value, setValue] = useState(standing?.own != null ? String(standing.own) : "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const n = Number(value);
  const valid = value.trim() !== "" && Number.isInteger(n) && n >= 1 && n <= MAX_LIMIT;
  const refusal = value.trim() !== "" && !valid ? "Enter a whole number from 1 up." : null;
  const pick = (next: string) => {
    const found = offered.find((u) => u.unit === next);
    if (!found) return;
    setUnit(found.unit);
    setValue(found.own != null ? String(found.own) : "");
    setError(null);
  };
  const save = async (limit: number | null) => {
    setBusy(true);
    setError(null);
    try {
      await setQuota(org, unit, limit);
      const words = UNIT_WORDS[unit].toLowerCase();
      onSaved(limit === null ? `Cleared the ${words} limit of ${org}` : `Set the ${words} limit of ${org}`);
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Limit of ${org}`}
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (valid) void save(n);
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            The org's own limit replaces the deployment's default
            {standing ? ` (${standing.default > 0 ? standing.default.toLocaleString() : "none"})` : ""}. A write past it
            is refused; revisions, deletes and erasures still go through.
          </p>
          <Select label="Unit" value={unit} onSelect={pick} triggerProps={{ "aria-label": "Unit" }}>
            {offered.map((u) => (
              <Select.Item key={u.unit} value={u.unit}>
                {UNIT_WORDS[u.unit]}
              </Select.Item>
            ))}
          </Select>
          <NumberField
            id="org-limit-value"
            label="Limit"
            min={1}
            step={1}
            value={value}
            onChange={(v) => setValue(String(v))}
            {...fieldError("org-limit-value-error", refusal)}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          {standing?.own != null && (
            <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void save(null)}>
              Clear
            </Button>
          )}
          <Button type="primary" htmlType="submit" disabled={busy || !valid} loading={busy}>
            Save
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
