import { useEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { Table } from "@clickhouse/click-ui/Table";
import { TextField } from "@clickhouse/click-ui/TextField";
import { useStore } from "../../lib/state";
import { hasPlatformAdminClaim } from "../../lib/role";
import {
  adminSettingReset,
  adminSettingSet,
  adminSettingsHistory,
  adminSettingsList,
  type ClickHouseFloor,
  type SettingChange,
  type SettingChanged,
  type SettingRow,
  type SettingWarning,
} from "../../api";
import { EmptyState } from "../../components/EmptyState";
import { useAbortableEffect } from "../../lib/hooks";
import { ListPager, usePageSize } from "../../components/ui/ListPager";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { BusyButton } from "../../components/ui/BusyButton";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { confirmAction } from "../../components/ConfirmDialog";
import { PageContainer } from "../../layout/PageContainer";
import { Alert, PageHeader, SectionHeading } from "../../components/ui";

const SOURCE_LABEL: Record<SettingRow["source"], string> = {
  override: "Override",
  dashboard: "Models & keys",
  env: "Environment",
  env_file: "Dotenv file",
  settings_file: "Settings file",
  inferred: "Inferred",
  default: "Default",
};

/** A value as the settings file would hold it. */
export function shown(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** What the edit field holds, as the server takes it: the text for a string setting
 *  (a namespace named `123` stays a string), else JSON when it parses, else the text,
 *  which the setting validates as its environment variable. */
export function parsed(text: string, row: Pick<SettingRow, "default">): unknown {
  if (typeof row.default === "string") return text;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

/** Off its default or overridden, as `settings.list changed` and `loom settings list
 *  --changed` mean it. */
export function changed(r: SettingRow): boolean {
  return r.source === "override" || shown(r.value) !== shown(r.default);
}

/** The settings a search keeps: by name or by what the description says. */
export function matching(rows: SettingRow[], query: string, changedOnly: boolean, liveOnly: boolean): SettingRow[] {
  const q = query.trim().toLowerCase();
  return rows.filter(
    (r) =>
      (!changedOnly || changed(r)) &&
      (!liveOnly || r.live) &&
      (!q || r.name.includes(q) || r.description.toLowerCase().includes(q)),
  );
}

/**
 * Deployment settings — platform admins only, as `/v1/admin/settings.*` is. Every
 * setting's value in force, where it came from and whether it is live; a live one takes
 * a deployment-wide override here, refused when someone changed it meanwhile.
 */
export function DeploymentSettings() {
  const whoami = useStore((s) => s.whoami);
  const [rows, setRows] = useState<SettingRow[] | null>(null);
  const [clickhouse, setClickhouse] = useState<ClickHouseFloor | null | undefined>(undefined);
  const [changes, setChanges] = useState<SettingChange[]>([]);
  const [error, setError] = useState<unknown>(null);
  const [query, setQuery] = useState("");
  const [changedOnly, setChangedOnly] = useState(true);
  const [liveOnly, setLiveOnly] = useState(false);
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = usePageSize("deployment-settings");
  const [reads, setReads] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  // The warnings of each setting's last change here, by name: shown under its row until
  // the row is changed again or undone. Not stored: leaving the page drops them. Each
  // keeps the value its change stored: an Undo sends that as `expected`, because the
  // listed row is the value before the change until the list is read again. A reset on a
  // replica that lacks the setting answers no row, and so no value.
  const [warnings, setWarnings] = useState<Warned>({});
  const warned = (name: string, after: SettingChanged) =>
    setWarnings((all) => ({ ...all, [name]: { found: after.warnings, stored: after.setting?.value } }));
  const allowed = hasPlatformAdminClaim(whoami);

  useAbortableEffect(
    (signal, live) => {
      if (!allowed) return;
      setError(null);
      setRefreshing(true);
      Promise.all([adminSettingsList({ signal }), adminSettingsHistory("", 20, { signal })])
        .then(([list, history]) => {
          if (!live()) return;
          setRows(list.settings);
          setClickhouse(list.clickhouse);
          setChanges(history);
        })
        .catch((e) => {
          if (live()) setError(e);
        })
        .finally(() => {
          if (live()) setRefreshing(false);
        });
    },
    [allowed, reads],
  );

  // A row that shows a notice stays whatever the filters: a reset to the default would
  // otherwise take the row off "Changed only", and its notice and Undo with it.
  const shownRows = useMemo(() => {
    const kept = new Set(matching(rows ?? [], query, changedOnly, liveOnly));
    return (rows ?? []).filter(
      (r) => kept.has(r) || (warnings[r.name]?.found ?? []).some((w) => warningSentence(w) !== ""),
    );
  }, [rows, query, changedOnly, liveOnly, warnings]);
  const pageRows = useMemo(() => shownRows.slice(page * pageSize, (page + 1) * pageSize), [shownRows, page, pageSize]);

  if (!allowed) {
    return (
      <PageContainer>
        <EmptyState
          icon="secure"
          title="Platform admins only"
          description="Deployment settings apply to every org on this Loom, so only a platform admin token may read or change them."
        />
      </PageContainer>
    );
  }

  const refresh = () => setReads((n) => n + 1);
  return (
    <PageContainer>
      <div className="mb-6">
        <PageHeader
          title="Deployment settings"
          actions={
            <BusyButton type="secondary" htmlType="button" iconLeft="refresh" onClick={refresh} busy={refreshing}>
              Refresh
            </BusyButton>
          }
        />
        <p className="text-sm text-text-muted max-w-2xl">
          The value every setting has on this replica and where it came from. A live setting takes an override here that
          every replica applies within seconds and that outlives a restart; the others change with the environment or
          the settings file and a restart.
        </p>
      </div>

      {clickhouse && <ClickHouseLine clickhouse={clickhouse} />}

      <ListToolbar
        label="Filter settings"
        count={rows ? `${shownRows.length.toLocaleString()} of ${rows.length.toLocaleString()}` : undefined}
      >
        <div className="min-w-0 flex-1">
          <SearchField
            value={query}
            onChange={(v) => {
              setQuery(v);
              setPage(0);
            }}
            placeholder="Filter by name or description — e.g. memory_ask_, recency…"
            aria-label="Filter settings"
          />
        </div>
        <Checkbox
          label="Changed only"
          checked={changedOnly}
          onCheckedChange={(x) => {
            setChangedOnly(x === true);
            setPage(0);
          }}
        />
        <Checkbox
          label="Live only"
          checked={liveOnly}
          onCheckedChange={(x) => {
            setLiveOnly(x === true);
            setPage(0);
          }}
        />
      </ListToolbar>

      {!!error && <ListState kind="error" things="settings" error={error} onRetry={refresh} />}
      {!error && rows === null && (
        <Table
          aria-label="Settings"
          aria-busy
          size="sm"
          headers={HEADERS}
          rows={[]}
          noDataMessage={<TableSkeleton label="Loading settings" />}
        />
      )}
      {!error && rows !== null && (
        <div className="space-y-2" aria-busy={refreshing || undefined}>
          <SettingsTable rows={pageRows} listed={rows} warnings={warnings} warned={warned} onChanged={refresh} />
          <ListPager
            label="Settings pages"
            page={page}
            pageSize={pageSize}
            shown={pageRows.length}
            total={shownRows.length}
            busy={refreshing}
            onPage={setPage}
            onPageSize={(n) => {
              setPageSize(n);
              setPage(0);
            }}
            topId="settings-list"
          />
        </div>
      )}

      {rows !== null && <RecentChanges changes={changes} />}
    </PageContainer>
  );
}

/** The ClickHouse version this deployment runs against Loom's floor: a badge when the
 *  floor admits it, an error when it does not, "version unread" when it could not be read. */
function ClickHouseLine({ clickhouse: { version, floor, admitted } }: { clickhouse: ClickHouseFloor }) {
  if (version !== null && admitted === false) {
    return (
      <div className="mb-4 max-w-2xl">
        <Alert
          role="alert"
          state="danger"
          text={`ClickHouse ${version} is below Loom's floor ${floor}: upgrade ClickHouse`}
        />
      </div>
    );
  }
  return (
    <div className="mb-4 flex items-center gap-2 text-sm">
      <span className="font-medium">ClickHouse</span>
      {version === null ? (
        <span className="text-text-muted">version unread · floor {floor}</span>
      ) : (
        <>
          <span className="font-mono">
            {version} · floor {floor}
          </span>
          <Badge text="Admitted" state="success" size="sm" />
        </>
      )}
    </div>
  );
}

/** What a warning of a stored change says; "" for a code this build does not know. */
export function warningSentence(w: SettingWarning): string {
  if (w.code === "bound_shorter_than_turns") {
    const n = (w.sources?.length ?? 0) + (w.more ?? 0);
    return `${w.setting} is now shorter than the time between turns of ${n} ${n === 1 ? "source" : "sources"}:`;
  }
  if (w.code === "interval_reaches_bound")
    return `${w.setting} is now at or above a copy bound: a source that lists everything has one turn per full interval, so its copies are withheld or deleted between turns. Raise the bound first.`;
  if (w.code === "advice_unavailable") return "The change is stored; the sources could not be checked.";
  return "";
}

/** Seconds between turns in days, hours and minutes: "2 h", "1 d 1 h", "45 s" under a minute. */
export function gapWords(seconds: number): string {
  if (seconds < 60) return `${seconds} s`;
  const parts = [
    [Math.floor(seconds / 86400), "d"],
    [Math.floor((seconds % 86400) / 3600), "h"],
    [Math.floor((seconds % 3600) / 60), "min"],
  ] as const;
  return parts
    .filter(([n]) => n > 0)
    .map(([n, unit]) => `${n} ${unit}`)
    .join(" ");
}

const HEADERS = [{ label: "Setting" }, { label: "Value" }, { label: "Source" }, { label: "" }];

/** The id of a row's control, so focus can land on it once it renders. */
const controlId = (kind: "change" | "value", name: string) => `setting-${kind}-${name}`;

/** The warnings of each setting's last change, by name, and the value that change stored. */
type Warned = Record<string, { found: SettingWarning[]; stored: SettingRow["value"] }>;

function SettingsTable({
  rows,
  listed,
  warnings,
  warned,
  onChanged,
}: {
  rows: SettingRow[];
  listed: SettingRow[];
  warnings: Warned;
  warned: (name: string, after: SettingChanged) => void;
  onChanged: () => void;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  // The value the edit started from: a Save sends it as `expected`, so a change made
  // elsewhere while the field was open is refused even when a Refresh shows it.
  const [expected, setExpected] = useState<SettingRow["value"]>(null);
  const [busy, setBusy] = useState(false);
  // What takes focus next; `stored` after a save, a reset or an undo. `leaves`: a reset to
  // the default takes the row off "Changed only", so until the list is read again focus
  // goes to the list, not to a Change button that may go with its row.
  const [focusNext, setFocusNext] = useState<{ id: string; stored?: boolean; leaves?: boolean } | null>(null);
  // The list of the render that first looked for `focusNext`: a stored change waits for
  // another one, and the read its `onChanged()` starts cannot land before that render.
  const firstLook = useRef<{ next: object; listed: SettingRow[] } | null>(null);
  // Whether the first look left focus on the list. Only then does the second look move
  // it on from there: a click in the table during the read puts focus on the list too,
  // and that user stays when the first look did not leave it there.
  const onList = useRef(false);
  useEffect(() => {
    if (!focusNext) return;
    const first = firstLook.current?.next === focusNext ? firstLook.current : { next: focusNext, listed };
    firstLook.current = first;
    const list = document.getElementById("settings-list");
    const active = document.activeElement;
    const read = !focusNext.stored || listed !== first.listed;
    // A stored change looks at once and when the list is read again, and takes focus
    // only from nothing: a control that stays keeps it, and so does a user who moved on.
    const free =
      !focusNext.stored || !active || active === document.body || (active === list && (!read || onList.current));
    const target = (read || !focusNext.leaves ? document.getElementById(focusNext.id) : null) ?? list;
    if (free) target?.focus();
    onList.current = !read && document.activeElement === list;
    if (read) setFocusNext(null);
  }, [focusNext, listed]);
  const close = (name: string, stored: boolean) => {
    setEditing(null);
    setFocusNext({ id: controlId("change", name), stored });
  };

  const save = async (row: SettingRow) => {
    setBusy(true);
    try {
      const after = await adminSettingSet(row.name, parsed(draft, row), expected);
      toast(`${row.name} is ${shown(after.setting?.value)} on every replica within seconds`, "ok");
      warned(row.name, after);
      close(row.name, true);
      onChanged();
    } catch (e) {
      toastError(`${row.name} not changed`, e);
    } finally {
      setBusy(false);
    }
  };
  const reset = async (row: SettingRow) => {
    if (
      !(await confirmAction({
        title: `Reset ${row.name}?`,
        message: "Every replica goes back to the value its environment or settings file gives, or the default.",
        confirmLabel: "Reset",
      }))
    )
      return;
    try {
      const after = await adminSettingReset(row.name, row.value);
      warned(row.name, after);
      setFocusNext({ id: controlId("change", row.name), stored: true, leaves: true });
      onChanged();
    } catch (e) {
      toastError(`${row.name} not reset`, e);
    }
  };
  // Takes a warned change back: the value before it when that was an override, else a
  // reset. A refusal (the value moved since) keeps the notice.
  const undo = async (row: SettingRow, w: SettingWarning, stored: SettingRow["value"]) => {
    setBusy(true);
    try {
      const after = undoIsReset(w)
        ? await adminSettingReset(row.name, stored)
        : await adminSettingSet(row.name, w.previous, stored);
      warned(row.name, after);
      setFocusNext({ id: controlId("change", row.name), stored: true, leaves: true });
      onChanged();
    } catch (e) {
      toastError(`${row.name} not changed back`, e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Table
      id="settings-list"
      tabIndex={-1}
      aria-label="Settings"
      size="sm"
      noDataMessage="No setting matches."
      headers={HEADERS}
      rows={rows.map((r) => ({
        id: r.name,
        items: [
          {
            label: (
              <div>
                <div className="flex items-center gap-1.5 flex-wrap">
                  <span className="font-mono text-sm">{r.name}</span>
                  {r.live && <Badge text="Live" state="info" size="sm" />}
                </div>
                {r.description && <div className="text-xs text-text-muted mt-0.5 max-w-xl">{r.description}</div>}
                {(warnings[r.name]?.found ?? []).map((w) => (
                  <ChangeWarning
                    key={w.code}
                    warning={w}
                    busy={busy}
                    onUndo={() => void undo(r, w, warnings[r.name]?.stored)}
                  />
                ))}
              </div>
            ),
            overflowMode: "wrap",
          },
          {
            label:
              editing === r.name ? (
                <TextField
                  id={controlId("value", r.name)}
                  aria-label={`New value for ${r.name}`}
                  value={draft}
                  onChange={(v) => setDraft(v)}
                  className="min-w-40"
                />
              ) : (
                <div>
                  <span className="font-mono text-sm break-all">{shown(r.value)}</span>
                  {shown(r.value) !== shown(r.default) && (
                    <div className="text-xs text-text-muted">default {shown(r.default)}</div>
                  )}
                </div>
              ),
            overflowMode: "wrap",
          },
          { label: <span className="text-xs text-text-muted">{SOURCE_LABEL[r.source]}</span> },
          {
            label: !r.live ? null : editing === r.name ? (
              <div className="flex gap-2">
                <Button type="primary" htmlType="button" loading={busy} onClick={() => void save(r)}>
                  Save
                </Button>
                <Button type="secondary" htmlType="button" onClick={() => close(r.name, false)}>
                  Cancel
                </Button>
              </div>
            ) : (
              <div className="flex gap-2">
                <Button
                  id={controlId("change", r.name)}
                  type="secondary"
                  htmlType="button"
                  aria-label={`Change ${r.name}`}
                  onClick={() => {
                    setEditing(r.name);
                    setDraft(shown(r.value));
                    setExpected(r.value);
                    setFocusNext({ id: controlId("value", r.name) });
                  }}
                >
                  Change
                </Button>
                {r.source === "override" && (
                  <Button
                    type="secondary"
                    htmlType="button"
                    aria-label={`Reset ${r.name}`}
                    onClick={() => void reset(r)}
                  >
                    Reset
                  </Button>
                )}
              </div>
            ),
          },
        ],
      }))}
    />
  );
}

/** One warning of a setting's last change, under its row: its sentence, the sources it
 *  names, and Undo when the warning carries the value before. */
function ChangeWarning({ warning, busy, onUndo }: { warning: SettingWarning; busy: boolean; onUndo: () => void }) {
  const sentence = warningSentence(warning);
  if (!sentence) return null;
  const sources = warning.sources ?? [];
  const more = warning.more ?? 0;
  return (
    <div className="mt-2 max-w-xl">
      <Alert
        role="status"
        state="warning"
        text={
          <div className="space-y-1 text-sm">
            <div className="break-words">{sentence}</div>
            {sources.length > 0 && (
              <ul className="font-mono text-xs break-all">
                {sources.map((s) => (
                  <li key={`${s.org}/${s.namespace}/${s.name}`}>
                    {s.org} / {s.namespace} / {s.name}: turns {gapWords(s.gap_seconds)} apart
                  </li>
                ))}
              </ul>
            )}
            {more > 0 && <div>and {more.toLocaleString()} more</div>}
            {warning.previous_source != null && (
              <Button
                type="secondary"
                htmlType="button"
                loading={busy}
                aria-label={`Undo the change of ${warning.setting}`}
                onClick={onUndo}
              >
                Undo
              </Button>
            )}
          </div>
        }
      />
    </div>
  );
}

/** Only an override is the deployment's value to set back; anything else but none (the
 *  reset of a setting this build lacks, or a warning without a value before, which have
 *  no undo) was the changing process's own, which a reset restores (as `loom settings
 *  history` marks it). */
export function undoIsReset(c: { previous_source?: string | null }): boolean {
  return c.previous_source != null && c.previous_source !== "override";
}

const CHANGE_HEADERS = [{ label: "When" }, { label: "Who" }, { label: "Setting" }, { label: "Change" }];

function RecentChanges({ changes }: { changes: SettingChange[] }) {
  return (
    <section className="mt-8">
      <SectionHeading label="Recent changes" />
      <Table
        aria-label="Recent setting changes"
        size="sm"
        noDataMessage="No setting has been changed here yet."
        headers={CHANGE_HEADERS}
        rows={changes.map((c, i) => ({
          id: `${c.ts}-${c.name}-${i}`,
          items: [
            { label: <ListTime time={c.ts} quiet /> },
            { label: <span className="font-mono text-xs">{c.actor}</span> },
            { label: <span className="font-mono text-sm">{c.name}</span> },
            {
              label: (
                <span className="font-mono text-xs">
                  {shown(c.previous)}
                  {undoIsReset(c) ? " (undo: reset)" : ""} → {shown(c.value)}
                  {c.cleared ? " (reset)" : ""}
                </span>
              ),
            },
          ],
        }))}
      />
    </section>
  );
}
