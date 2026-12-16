import { useId, useState, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { AuditEntry } from "../../api";
import { listDocumentAudit } from "../../api/auditDocument";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { listTimeTitle } from "../../lib/format";
import { typeNoun } from "../../lib/knowledgeSources";
import { Alert } from "../../components/ui/Alert";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { dayGroups, documentVerdict, isZoomLink, timeline, type KnownHashes, type SourceKinds } from "./auditGroups";

export const CHECK_DOCUMENT = "Check a document";
export const ADDRESS_HELP =
  "A document's address, or a Google Drive or Slack link to it. For a Zoom transcript, check by meeting date.";
export const DAY_HELP =
  "Finds the transcripts of that day deleted for good, by retention, follow-the-store, an exclusion rule or an erasure. A transcript excluded with a restorable copy is listed with its title in the source's details under Excluded.";
export const NOT_YET = "This server can't check documents yet. Try again after the upgrade.";
export const REFUSED = "Only a namespace admin can check a document.";
export const NONE = "No deletion recorded for this document.";
export const FIRST_100 = "Showing the first 100 transcripts of that day.";
const DAY_FORMAT = "Enter the day as YYYY-MM-DD.";

// The inputs a server a release behind names in `ignored_args`.
const DOCUMENT_FIELDS = ["document", "document_source", "document_day"];
const PAGE = 100;
// Five pages hold every row one document collects.
const MAX_ROWS = 500;
// The server's cap on one day's transcripts.
const MAX_DAY_DOCUMENTS = 100;
const DAY = /^\d{4}-\d{2}-\d{2}$/;

type Mode = "address" | "day";
const MODES: { value: Mode; label: string }[] = [
  { value: "address", label: "Address or link" },
  { value: "day", label: "Meeting date" },
];

export interface CheckSource {
  name: string;
  kind: string;
}

type Answer =
  | { kind: "address"; rows: AuditEntry[]; known: KnownHashes; value: string }
  | { kind: "day"; rows: AuditEntry[]; source: string; day: string }
  | { kind: "not_yet" }
  | { kind: "refused" }
  | { kind: "failed"; error: unknown };

/** Every matching row, newest first, up to MAX_ROWS, and the hashes the server matched them
 *  on; null when the server ignored the document fields (a release behind), which answers
 *  every row unfiltered. */
async function readRows(
  scope: { org: string; namespace: string },
  filter: { document?: string; document_source?: string; document_day?: string },
): Promise<{ rows: AuditEntry[]; known: KnownHashes } | null> {
  const rows: AuditEntry[] = [];
  let cursor: string | undefined;
  for (;;) {
    const page = await listDocumentAudit(scope, { ...filter, limit: PAGE, ...(cursor ? { cursor } : {}) });
    if (page.ignored_args?.some((a) => DOCUMENT_FIELDS.includes(a))) return null;
    rows.push(...(page.rows ?? []));
    cursor = page.next_cursor ?? undefined;
    if (!cursor || rows.length >= MAX_ROWS)
      return { rows: rows.slice(0, MAX_ROWS), known: new Set(page.document_sha256s ?? []) };
  }
}

/** **Check a document**: whether and why one document was deleted, by its address or a
 *  link, or a recording source's transcripts of one meeting day. Admins of the namespace. */
export function CheckDocument({
  open,
  onOpenChange,
  org,
  namespace,
  sources,
  kinds,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  org: string;
  namespace: string;
  /** The namespace's sources; null while they load. */
  sources: readonly CheckSource[] | null;
  kinds: SourceKinds;
}) {
  const id = useId();
  const recording = (sources ?? []).filter((s) => s.kind === "recording").map((s) => s.name);
  const [mode, setMode] = useState<Mode>("address");
  const [value, setValue] = useState("");
  const [source, setSource] = useState("");
  const [day, setDay] = useState("");
  const [dayError, setDayError] = useState("");
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState<Answer | null>(null);
  const shownMode: Mode = mode === "day" && recording.length > 0 ? "day" : "address";
  const chosenSource = source || recording[0] || "";

  const check = async (e?: FormEvent) => {
    e?.preventDefault();
    const scope = { org, namespace };
    if (shownMode === "day") {
      if (!DAY.test(day.trim())) {
        setDayError(DAY_FORMAT);
        return;
      }
      setDayError("");
    } else if (!value.trim()) return;
    setBusy(true);
    try {
      if (shownMode === "day") {
        const filter = { document_source: chosenSource, document_day: day.trim() };
        const read = await readRows(scope, filter);
        setAnswer(read ? { kind: "day", rows: read.rows, source: chosenSource, day: day.trim() } : { kind: "not_yet" });
      } else {
        const read = await readRows(scope, { document: value.trim() });
        setAnswer(read ? { kind: "address", ...read, value: value.trim() } : { kind: "not_yet" });
      }
    } catch (err) {
      setAnswer(
        err instanceof ApiError && err.code === "AUTH_INSUFFICIENT"
          ? { kind: "refused" }
          : { kind: "failed", error: err },
      );
    } finally {
      setBusy(false);
    }
  };

  const toDay = () => {
    setMode("day");
    setAnswer(null);
  };

  return (
    <Modal open={open} onOpenChange={onOpenChange} title={CHECK_DOCUMENT} className="max-w-[640px]">
      <form onSubmit={(e) => void check(e)} className="flex flex-col gap-4">
        {recording.length > 0 && (
          <span className="flex">
            <ButtonGroup
              aria-label="Check by"
              options={MODES}
              selected={shownMode}
              onClick={(v) => {
                setMode(v as Mode);
                setAnswer(null);
              }}
            />
          </span>
        )}
        {shownMode === "address" ? (
          <div>
            <TextField
              label="Address or link"
              value={value}
              onChange={setValue}
              maxLength={2048}
              autoComplete="off"
              aria-describedby={`${id}-address-help`}
            />
            <p id={`${id}-address-help`} className="m-0 mt-1 text-xs text-text-muted">
              {ADDRESS_HELP}
            </p>
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            <Select
              label="Source"
              value={chosenSource}
              onSelect={(v) => setSource(v)}
              triggerProps={{ "aria-label": "Source" }}
            >
              {recording.map((name) => (
                <Select.Item key={name} value={name}>
                  {name}
                </Select.Item>
              ))}
            </Select>
            <div>
              <TextField
                label="Meeting date (UTC)"
                value={day}
                onChange={setDay}
                placeholder="YYYY-MM-DD"
                maxLength={10}
                autoComplete="off"
                aria-describedby={`${id}-day-help`}
                error={dayError || undefined}
              />
              <p id={`${id}-day-help`} className="m-0 mt-1 text-xs text-text-muted">
                {DAY_HELP}
              </p>
            </div>
          </div>
        )}
        <span className="flex">
          <BusyButton type="primary" htmlType="submit" busy={busy}>
            Check
          </BusyButton>
        </span>
      </form>
      {answer && (
        <output className="mt-5 block" aria-live="polite">
          <Answered answer={answer} kinds={kinds} onDay={recording.length > 0 ? toDay : undefined} />
        </output>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onOpenChange(false)}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}

function Answered({ answer, kinds, onDay }: { answer: Answer; kinds: SourceKinds; onDay?: () => void }) {
  if (answer.kind === "not_yet") return <Alert state="warning" size="small" text={NOT_YET} />;
  if (answer.kind === "refused") return <Alert state="danger" size="small" text={REFUSED} />;
  if (answer.kind === "failed")
    return <Alert state="danger" size="small" text={humanizeError(answer.error, { read: true })} />;
  if (answer.kind === "address") {
    const verdict = documentVerdict(answer.rows, kinds, answer.known);
    if (!verdict) return isZoomLink(answer.value) ? <ZoomMiss onDay={onDay} /> : <p className="m-0 text-sm">{NONE}</p>;
    return <Verdict sentence={verdict.sentence} rows={answer.rows} kinds={kinds} known={answer.known} />;
  }
  const all = dayGroups(answer.rows);
  const groups = all
    .map((g) => {
      const known = new Set([g.address]);
      return { ...g, known, verdict: documentVerdict(g.rows, kinds, known) };
    })
    .filter((g) => g.verdict !== null);
  if (groups.length === 0)
    return (
      <p className="m-0 text-sm">
        No deletion recorded for a transcript of <span className="font-mono">{answer.source}</span> that started on{" "}
        {answer.day} (UTC).
      </p>
    );
  return (
    <div className="flex flex-col gap-4">
      {groups.map((g) => (
        <section key={g.address} aria-label={`Meeting at ${listTimeTitle(g.itemTime)}`}>
          <h3 className="m-0 mb-1 text-sm font-semibold">
            Meeting at {listTimeTitle(g.itemTime) || "an unknown time"}
          </h3>
          <Verdict sentence={g.verdict?.sentence ?? ""} rows={g.rows} kinds={kinds} known={g.known} />
        </section>
      ))}
      {all.length >= MAX_DAY_DOCUMENTS && <p className="m-0 text-xs text-text-muted">{FIRST_100}</p>}
    </div>
  );
}

/** The sentence, then each matching row as a timeline line; never a title. */
function Verdict({
  sentence,
  rows,
  kinds,
  known,
}: {
  sentence: string;
  rows: AuditEntry[];
  kinds: SourceKinds;
  known: KnownHashes;
}) {
  return (
    <div>
      <p className="m-0 text-sm text-text">{sentence}</p>
      <ul className="m-0 mt-2 list-none p-0 text-xs text-text-muted">
        {timeline(rows, kinds, known).map((e, i) => (
          <li key={`${e.ts}-${i}`} className="py-0.5">
            {[
              listTimeTitle(e.ts),
              e.label,
              e.actor,
              e.cause,
              e.item_type ? typeNoun(e.item_type, 1) : "",
              e.item_time ? listTimeTitle(e.item_time) : "",
            ]
              .filter(Boolean)
              .join(" · ")}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** A Zoom link names no stored transcript: the check by meeting date is the way. */
function ZoomMiss({ onDay }: { onDay?: () => void }) {
  return (
    <p className="m-0 text-sm">
      Zoom links can't be matched to a stored transcript.{" "}
      {onDay ? (
        <>
          <Button type="empty" htmlType="button" onClick={onDay} className="inline">
            Check by meeting date
          </Button>{" "}
          instead,
        </>
      ) : (
        "Check by meeting date instead,"
      )}{" "}
      use the transcript's address, or open the deletion pass in Events, which lists each removed transcript by its
      meeting time.
    </p>
  );
}
