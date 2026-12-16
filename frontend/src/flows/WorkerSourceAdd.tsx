/**
 * Registering a worker source, from a connected account's row in the Worker accounts
 * dialog. The row gives the worker, the profile, the person's own account and what the
 * collection approves on it, so the dialog asks only for a name, how the source is read and
 * its resources, typed or picked from the account's list. Nothing is registered without a
 * preview that holds: the preview proves the account reads every resource and says who
 * reads the source and whether a copy is kept, and Add source sends the previewed request
 * again with the preview's proof. The ids and titles stay in this component's state. Loaded
 * on first use, behind `lazy()`.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  previewWorkerSource,
  registerWorkerSource,
  type WorkerAccountIds,
  type WorkerSourcePreview,
  type WorkerSourceSetupBody,
} from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ChoiceGroup, fieldError, Loading, MetaList, MetaRow } from "../components/ui";
import { humanizeError } from "../lib/errorWords";
import { writeWarning } from "../lib/errors";
import { clockTime } from "../lib/format";
import { useMounted } from "../lib/hooks";
import { normalisedName, sourceNameProblem } from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { workerAccountStatusWords, workerCapabilityStatusWords, workerStatusWords } from "../lib/workerStatusWords";
import { DialogFrame, ErrorNote } from "./TaskDialogFrame";
import { expired, resourceProblem, usePreviewExpiry, WorkerResourceField } from "./WorkerSourceEdit";

type Mode = WorkerSourceSetupBody["mode"];

// The modes this dialog registers, in the order it offers them: the one that keeps no copy
// first.
const MODES: readonly { value: Mode; label: string; hint: string }[] = [
  { value: "live", label: "Live", hint: "Reads a resource when someone asks and keeps no copy." },
  { value: "snapshot", label: "Snapshot", hint: "Keeps a copy of each resource, read once." },
  {
    value: "selected_refresh",
    label: "Scheduled refresh",
    hint: "Keeps a copy of each resource and reads it again on a schedule.",
  },
];

// The server's bounds on a refresh interval, 300 to 86,400 seconds, in the field's minutes.
const MIN_MINUTES = 5;
const MAX_MINUTES = 1440;

const CHECKING = "Checking each resource through your account";
const NAME_TAKEN = "A source already has this name: choose another.";
const NO_LONGER_HOLDS = "The preview no longer holds: preview again.";

const READERS = new Map([
  ["owner_only", "Only you, through your own account."],
  ["current_team_access", "Members of the collection, each through their own linked account."],
]);

/** A preview the server answered `ok`, with the request it was made for: Add source sends
 *  that request again, never one built from the fields. */
interface Shown {
  setup: WorkerSourceSetupBody;
  fingerprint: string;
  evidence: string;
  /** Unix seconds after which the server refuses the proof; null when it named none. */
  expiresAt: number | null;
  /** The answer says who reads and whether a copy is kept, in words this dashboard has:
   *  Add source waits for both. */
  stated: boolean;
  reads: string;
  copy: string;
  disclosure: string;
  selected: number | null;
}

/** An `ok` answer as the preview the dialog holds; null when it carries no proof, which is
 *  no preview to register with. */
function shownOf(setup: WorkerSourceSetupBody, out: WorkerSourcePreview): Shown | null {
  const { fingerprint, evidence } = out;
  if (out.status !== "ok" || !fingerprint || !evidence) return null;
  const reads = READERS.get(out.reader_policy ?? "");
  return {
    setup,
    fingerprint,
    evidence,
    expiresAt: typeof out.expires_at === "number" ? out.expires_at : null,
    stated: reads !== undefined && typeof out.stores_copy === "boolean",
    reads: reads ?? "This server states a rule this dashboard does not know.",
    copy:
      out.stores_copy === true
        ? "Loom stores a copy of each resource."
        : out.stores_copy === false
          ? "None: Loom keeps no copy."
          : "This server does not say whether a copy is kept.",
    disclosure: out.disclosure ?? "",
    selected: typeof out.selected === "number" ? out.selected : null,
  };
}

/** The sentence for an answer that previewed nothing or, with `saved`, registered nothing;
 *  a word this dashboard does not know is shown as sent. */
function refusalWords(status: string, saved = false): string {
  if (status === "name_taken") return NAME_TAKEN;
  // An `ok` without its proof is no preview either.
  if (status === "stale" || status === "ok") return NO_LONGER_HOLDS;
  // Only the person repeats either call: a busy worker at the preview, a busy Loom at the save.
  if (status === "overloaded") return saved ? workerAccountStatusWords(status) : workerCapabilityStatusWords(status);
  return workerStatusWords(status);
}

export function WorkerSourceAddDialog({
  open,
  onOpenChange,
  org,
  namespace,
  account,
  approvedModes,
  approvedTeamAccess,
  onAdded,
  onUnserved,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** The person's own connected account the source reads through. */
  account: WorkerAccountIds;
  /** The modes the collection approves on the account's profile. */
  approvedModes: string[];
  /** Whether the collection approves team reads on the account's profile. */
  approvedTeamAccess: boolean;
  /** The server added the source, or the answer of a save was lost: the list is read again. */
  onAdded: () => void;
  /** This server knows no preview: the dialog closes and is not offered again. */
  onUnserved: () => void;
}) {
  const mounted = useMounted();
  const nameError = useId();
  const everyError = useId();
  const modes = MODES.filter(({ value }) => approvedModes.includes(value));
  const [name, setName] = useState("");
  const [mode, setMode] = useState<Mode>(modes[0]?.value ?? "live");
  const [every, setEvery] = useState("60");
  const [team, setTeam] = useState(false);
  const [ids, setIds] = useState<string[]>([]);
  // The resources were typed or picked at least once: an empty list is then a problem.
  const [touched, setTouched] = useState(false);
  const [phase, setPhase] = useState<"idle" | "checking" | "saving">("idle");
  const [shown, setShown] = useState<Shown | null>(null);
  // Why the last preview or save registered nothing, or how a call failed.
  const [refused, setRefused] = useState("");
  // The preview in flight, for Cancel and for a dialog closed under it.
  const check = useRef<AbortController | null>(null);
  useEffect(() => () => check.current?.abort(), []);

  // A preview past its expiry is discarded, never sent to learn that it is stale.
  const expire = () => {
    setShown(null);
    setRefused(NO_LONGER_HOLDS);
  };
  usePreviewExpiry(shown?.expiresAt ?? null, expire);

  const refreshed = mode === "selected_refresh";
  const teamOffered = mode === "live" && approvedTeamAccess;
  const minutes = Number(every);
  const nameProblem = name.trim() ? sourceNameProblem(name) : "";
  const everyProblem =
    refreshed && !(Number.isInteger(minutes) && minutes >= MIN_MINUTES && minutes <= MAX_MINUTES)
      ? "A whole number of minutes, 5 to 1,440."
      : "";
  const idsProblem = touched ? resourceProblem(ids) : "";
  const previewable =
    phase === "idle" && modes.length > 0 && !sourceNameProblem(name) && !everyProblem && !resourceProblem(ids);

  /** A field's setter that also discards the preview, which was of other values. */
  const edit =
    <T,>(set: (value: T) => void) =>
    (value: T) => {
      set(value);
      setShown(null);
      setRefused("");
    };

  const preview = async () => {
    if (!previewable) return;
    const setup: WorkerSourceSetupBody = {
      name: normalisedName(name),
      worker_id: account.workerId,
      profile_digest: account.profileDigest,
      connection_id: account.connectionId,
      mode,
      interval_seconds: refreshed ? minutes * 60 : null,
      team_access: teamOffered && team,
      selection: ids.map((id) => ({ type: "resource" as const, id })),
    };
    const running = new AbortController();
    check.current = running;
    setPhase("checking");
    setShown(null);
    setRefused("");
    try {
      const out = await previewWorkerSource({ org, namespace }, setup, { signal: running.signal });
      if (running.signal.aborted) return;
      const answered = shownOf(setup, out);
      if (answered) setShown(answered);
      else setRefused(refusalWords(out.status));
    } catch (e) {
      // A preview writes nothing; one that Cancel or a closed dialog stopped did not fail.
      if (running.signal.aborted) return;
      if (isOpAbsent(e)) {
        onUnserved();
        onOpenChange(false);
      } else setRefused(humanizeError(e, { read: true }));
    } finally {
      if (!running.signal.aborted) {
        check.current = null;
        setPhase("idle");
      }
    }
  };

  const stop = () => {
    check.current?.abort();
    check.current = null;
    setPhase("idle");
  };

  const save = async () => {
    if (!shown?.stated || phase !== "idle") return;
    if (expired(shown.expiresAt)) {
      expire();
      return;
    }
    setPhase("saving");
    setRefused("");
    try {
      const out = await registerWorkerSource({ org, namespace }, shown.setup, shown.fingerprint, shown.evidence);
      if (!mounted.current) return;
      if (out.status !== "ok") {
        // The server no longer honours the preview: it is not sent again.
        if (out.status === "stale") setShown(null);
        setRefused(refusalWords(out.status, true));
        return;
      }
      toast(`Source ${out.name || shown.setup.name} added.`, "ok");
      onAdded();
      onOpenChange(false);
    } catch (e) {
      if (!mounted.current) return;
      setRefused(humanizeError(e));
      // The answer was lost, so the source may be registered: the preview is not sent
      // again, and the list is read again to show whether it is. A refusal wrote nothing.
      if (writeWarning(e)) {
        setShown(null);
        onAdded();
      }
    } finally {
      if (mounted.current) setPhase("idle");
    }
  };

  const busy = phase !== "idle";
  const only = modes.length === 1 ? modes[0] : null;
  return (
    <DialogFrame
      open={open}
      // A save in flight holds the dialog, so its answer is shown and the list is read again.
      onOpenChange={(v) => {
        if (phase !== "saving") onOpenChange(v);
      }}
      title="Add a worker source"
      // It opens over the Worker accounts dialog.
      layer="confirm"
      description="Name the source, choose how it is read and list its resources. A preview shows who reads it and whether a copy is kept before anything is added."
      footer={
        <>
          {/* While a check runs, Cancel stops it and keeps what was entered. */}
          <Button
            type="secondary"
            htmlType="button"
            disabled={phase === "saving"}
            onClick={() => (phase === "checking" ? stop() : onOpenChange(false))}
          >
            Cancel
          </Button>
          <Button
            type="secondary"
            htmlType="button"
            loading={phase === "checking"}
            disabled={!previewable}
            onClick={() => void preview()}
          >
            Preview
          </Button>
          <Button
            type="primary"
            htmlType="button"
            loading={phase === "saving"}
            disabled={!shown?.stated || busy}
            onClick={() => void save()}
          >
            Add source
          </Button>
        </>
      }
    >
      <TextField
        label="Name"
        spellCheck={false}
        value={name}
        onChange={edit(setName)}
        disabled={busy}
        {...fieldError(nameError, nameProblem)}
      />
      {only ? (
        <MetaList>
          <MetaRow label="Mode">
            {only.label}. {only.hint}
          </MetaRow>
        </MetaList>
      ) : (
        <ChoiceGroup label="Mode" value={mode} onChange={edit(setMode)} options={modes} disabled={busy} />
      )}
      {refreshed && (
        <NumberField
          label="Refresh every (minutes)"
          min={MIN_MINUTES}
          max={MAX_MINUTES}
          step={1}
          value={every}
          onChange={edit(setEvery)}
          disabled={busy}
          {...fieldError(everyError, everyProblem)}
        />
      )}
      {teamOffered && (
        <Checkbox
          label="Other members can read it through their own accounts"
          checked={team}
          disabled={busy}
          onCheckedChange={(checked) => edit(setTeam)(checked === true)}
        />
      )}
      <WorkerResourceField
        org={org}
        namespace={namespace}
        account={account}
        ids={ids}
        onChange={(next) => {
          setTouched(true);
          edit(setIds)(next);
        }}
        disabled={busy}
        problem={idsProblem}
      />
      {phase === "checking" && <Loading layout="inline" label={CHECKING} />}
      {/* Mounted before it has text, so the preview is announced when it arrives. */}
      <div role="status">
        {shown && (
          <MetaList>
            <MetaRow label="Who reads">{shown.reads}</MetaRow>
            <MetaRow label="Copies">{shown.copy}</MetaRow>
            {shown.disclosure && <MetaRow label="What it reads">{shown.disclosure}</MetaRow>}
            {shown.selected !== null && <MetaRow label="Resources">{shown.selected} selected</MetaRow>}
            {shown.expiresAt !== null && <MetaRow label="Preview holds until">{clockTime(shown.expiresAt)}</MetaRow>}
          </MetaList>
        )}
      </div>
      {refused && <ErrorNote>{refused}</ErrorNote>}
    </DialogFrame>
  );
}
