/**
 * Exclude from its source… on a source that takes exclusion rules: a restorable exclusion
 * (`knowledge.source.exclude`), a document rule that deletes the copy for good, or on a
 * Zoom transcript a meeting rule that never reads its series again (both
 * `knowledge.source.set_rules`). The first two record why and who asked. The caller sends
 * the document rule's dry run first (`probeDocumentRule`), with the reason and requester
 * the fields open on, and opens this with its answer: the Library from a row, a removal
 * request from its report.
 */
import { useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { inspectRemovalEffects } from "../api/knowledge";
import { setSourceRules, type SetRulesResult } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { Alert, ChoiceGroup, Loading, type ChoiceOption } from "../components/ui";
import { ApiError } from "../lib/errors";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import {
  countingSeries,
  DELETE_FOR_GOOD,
  DELETE_FOR_GOOD_BUTTON,
  deletedForGoodToast,
  deleteForGoodBody,
  EXCLUDE,
  EXCLUDE_CHOICES_LABEL,
  excludeDescription,
  excludeTitle,
  HELD_NOT_RESTORABLE,
  heldByRuleBody,
  heldDeletedToast,
  heldDeleteBody,
  neverReadSeries,
  RESTORABLE_CHOICE,
  restorableChoiceBody,
  ruleAlreadySays,
  seriesBody,
  seriesRuleToast,
  type RemovalAsk,
  type WouldDelete,
} from "../lib/knowledgeSources";
import { sendExclusion } from "../lib/sourceExclusion";
import { documentRule, isPreviewStale, RULE_WORDS, rulesErrorLine, type RuleInput } from "../lib/sourceRules";
import { FIRST_ASK, RemovalAskFields, sameAsk } from "./RemovalAskFields";
import { RuleSamples } from "./RuleSamples";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

/** What the person chose and the server took: Documents.tsx reloads; a removal request
 *  records it as its resolution. */
export type ExcludeOutcome =
  | { kind: "excluded" }
  | { kind: "deleted_for_good"; rule_id: string }
  | { kind: "rule_added"; rule_id: string };

export type ExcludeChoice = "restorable" | "delete" | "series";

/** The samples the series choice shows of its matches. */
const SERIES_SAMPLES = 5;

/** The stored rule a dry run names in place of the rule it was asked to add; "" when it
 *  would add one. A dry run's preview carries a rule id only for such a repeat. */
function existingRuleId(out: SetRulesResult | null): string {
  return out?.previews[0]?.rule_id ?? "";
}

/** Whether a legal hold keeps the copy: the document rule's dry run counts it held, or
 *  names a stored document rule while the copy is still listed, whose deletion only a
 *  hold defers. */
function heldCopy(probe: SetRulesResult | null): boolean {
  return (probe?.would_delete?.documents_on_hold ?? 0) > 0 || existingRuleId(probe) !== "";
}

/** The choice selected on open: the restorable one when the dry run was refused, which
 *  leaves Delete for good now unavailable; Delete for good now on a copy a legal hold
 *  keeps, which cannot be excluded; else what the caller asks. The series choice needs
 *  its own dry run, so it is never selected on open. */
export function startingChoice(
  probe: SetRulesResult | null,
  initialChoice: "restorable" | "delete" = "restorable",
): ExcludeChoice {
  if (probe === null) return "restorable";
  return heldCopy(probe) ? "delete" : initialChoice;
}

/** Whether a dry run counts what the one shown counted: a confirm may then use its hash. */
function sameCounts(a: WouldDelete, b: WouldDelete): boolean {
  return a.documents === b.documents && (a.documents_on_hold ?? 0) === (b.documents_on_hold ?? 0);
}

/** The series choice's own dry run, sent once when it is first picked. */
type Series =
  | { step: "idle" }
  | { step: "counting" }
  | { step: "ready"; out: SetRulesResult; stale: boolean }
  | { step: "failed"; error: string };

export function ExcludeDialog({
  place,
  source,
  doc,
  probe,
  probeError,
  initialChoice,
  onDone,
  onClose,
}: {
  place: { org: string; namespace: string };
  /** The source's name. */
  source: string;
  doc: { source_uri: string; title: string };
  /** The document rule's dry run; null when it was refused. */
  probe: SetRulesResult | null;
  /** The refused dry run's words; "" with a probe. */
  probeError: string;
  /** The choice selected on open, when `startingChoice` allows it; default "restorable". */
  initialChoice?: "restorable" | "delete";
  /** The server took the choice; the dialog then closes. */
  onDone: (outcome: ExcludeOutcome) => void;
  onClose: () => void;
}) {
  const mounted = useMounted();
  // Seeded once: a later dry run never moves it.
  const [choice, setChoice] = useState<ExcludeChoice>(() => startingChoice(probe, initialChoice));
  // The document rule's dry run this dialog sent again after `preview_stale`, or for a reason
  // or requester whose counts differ, and the reason and requester it was sent with.
  const [fresh, setFresh] = useState<SetRulesResult | null>(null);
  const [freshAsk, setFreshAsk] = useState<RemovalAsk>(FIRST_ASK);
  const [asked, setAsked] = useState<RemovalAsk>(FIRST_ASK);
  const [series, setSeries] = useState<Series>({ step: "idle" });
  const [effects, setEffects] = useState<{ unfrozen: number; frozen: number } | null>(null);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const done = useRef(false);

  const counted = fresh ?? probe;
  // The reason and requester the shown preview binds: the caller's dry run sends the first.
  const countedAsk = fresh ? freshAsk : FIRST_ASK;
  const held = heldCopy(counted);
  const documentRuleId = existingRuleId(counted);
  const meetingId = counted?.previews[0]?.meeting_id ?? "";
  const transcript = !!meetingId || (counted?.would_delete?.by_type.meeting_transcript ?? 0) > 0;
  const seriesRule: RuleInput = { kind: "meeting", value: { meeting_id: meetingId } };
  const confirmed = typed.trim() === source;

  // The decisions mined from the copy, for the choices whose words the dry run lacks.
  useAbortableEffect(
    async (signal, live) => {
      const read = await inspectRemovalEffects(place, [doc.source_uri], signal);
      if (live()) setEffects(read);
    },
    [place.org, place.namespace, doc.source_uri],
  );

  const finish = (outcome: ExcludeOutcome) => {
    done.current = true;
    onDone(outcome);
    onClose();
  };

  const countSeries = async (stale: boolean) => {
    setSeries({ step: "counting" });
    try {
      const out = await setSourceRules(place, source, { add: [seriesRule], dry_run: true });
      if (mounted.current) setSeries({ step: "ready", out, stale });
    } catch (e) {
      if (mounted.current) setSeries({ step: "failed", error: rulesErrorLine(e) });
    }
  };

  const pick = (next: ExcludeChoice) => {
    setChoice(next);
    setTyped("");
    setError(null);
    if (next === "series" && (series.step === "idle" || series.step === "failed")) void countSeries(false);
  };

  // Runs one write. A refusal leaves the dialog open with its words; one that says the
  // dry run no longer holds (`again`) counts again and asks for the name again.
  const write = async (run: () => Promise<void>, again: (e: unknown) => boolean, recount: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await run();
    } catch (e) {
      if (!mounted.current) return;
      if (!again(e)) {
        setError(rulesErrorLine(e));
        return;
      }
      setTyped("");
      await recount();
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const exclude = async () => {
    setBusy(true);
    // sendExclusion words its own toast, a refusal included.
    const took = await sendExclusion(place, source, doc, "exclude", asked);
    if (!mounted.current) return;
    setBusy(false);
    if (took) finish({ kind: "excluded" });
  };

  const countDocument = async () => {
    try {
      const out = await setSourceRules(place, source, {
        add: [documentRule(doc, asked)],
        dry_run: true,
      });
      if (!mounted.current) return;
      setFresh(out);
      setFreshAsk(asked);
    } catch (e) {
      if (mounted.current) setError(rulesErrorLine(e));
    }
  };

  const deleteForGood = (shown: WouldDelete) =>
    write(
      async () => {
        let preview = shown.preview_sha256;
        if (!sameAsk(asked, countedAsk)) {
          // The preview binds the reason and requester: counted again with them, the
          // confirm goes on only while the counts shown still hold.
          const again = await setSourceRules(place, source, {
            add: [documentRule(doc, asked)],
            dry_run: true,
          });
          if (!mounted.current) return;
          const recounted = again.would_delete;
          if (!recounted || !sameCounts(recounted, shown)) {
            setFresh(again);
            setFreshAsk(asked);
            setTyped("");
            return;
          }
          preview = recounted.preview_sha256;
        }
        const out = await setSourceRules(place, source, {
          add: [documentRule(doc, asked)],
          confirm: typed.trim(),
          preview_sha256: preview,
        });
        if (!mounted.current) return;
        // What the confirm deleted at once, a held copy counted apart.
        const kept = (out.would_delete?.documents_on_hold ?? 0) > 0;
        toast(kept ? heldDeletedToast(doc.title) : deletedForGoodToast(doc.title, source), "ok");
        finish({ kind: "deleted_for_good", rule_id: out.previews[0]?.rule_id ?? "" });
      },
      isPreviewStale,
      countDocument,
    );

  const addSeries = (out: SetRulesResult) => {
    const would = out.would_delete;
    return write(
      async () => {
        const added = await setSourceRules(
          place,
          source,
          would
            ? { add: [seriesRule], confirm: typed.trim(), preview_sha256: would.preview_sha256 }
            : { add: [seriesRule] },
        );
        if (!mounted.current) return;
        toast(seriesRuleToast(source, meetingId, added.pending_changes[0]), "ok");
        finish({ kind: "rule_added", rule_id: added.previews[0]?.rule_id ?? "" });
      },
      // A rule that matched nothing at its dry run and now matches asks for the name.
      (e) => isPreviewStale(e) || (!would && e instanceof ApiError && e.code === "CONFIRM_REQUIRED"),
      () => countSeries(true),
    );
  };

  const options: ChoiceOption<ExcludeChoice>[] = [
    { value: "restorable", label: RESTORABLE_CHOICE, unavailable: held ? HELD_NOT_RESTORABLE : undefined },
    { value: "delete", label: DELETE_FOR_GOOD, unavailable: counted ? undefined : probeError },
    ...(meetingId ? [{ value: "series" as const, label: neverReadSeries(meetingId) }] : []),
  ];
  const would = counted?.would_delete ?? null;
  const ready = series.step === "ready" ? series.out : null;
  const seriesWould = ready?.would_delete ?? null;
  // A meeting rule the source already has: nothing to add.
  const seriesRuleId = existingRuleId(ready);

  const typedName = (
    <TextField
      label={
        <>
          Type <span className="font-mono">{source}</span> to confirm
        </>
      }
      value={typed}
      autoComplete="off"
      onChange={setTyped}
    />
  );

  let body: ReactNode = null;
  let action: ReactNode = null;
  const askFields = <RemovalAskFields value={asked} onChange={setAsked} disabled={busy} />;
  if (choice === "restorable" && !held) {
    body = (
      <>
        <p className="text-sm">{restorableChoiceBody(effects)}</p>
        {askFields}
      </>
    );
    action = (
      <Button type="danger" htmlType="button" loading={busy} onClick={() => void exclude()}>
        {EXCLUDE}
      </Button>
    );
  } else if (choice === "delete" && would) {
    body = (
      <>
        {fresh && <Alert state="warning" text={RULE_WORDS.stale} />}
        <p className="text-sm">
          {held ? heldDeleteBody(source, transcript, effects?.unfrozen ?? null) : deleteForGoodBody(would, transcript)}
        </p>
        {askFields}
        {typedName}
      </>
    );
    action = (
      <Button
        type="danger"
        htmlType="button"
        loading={busy}
        disabled={!confirmed}
        onClick={() => void deleteForGood(would)}
      >
        {DELETE_FOR_GOOD_BUTTON}
      </Button>
    );
  } else if (choice === "delete" && documentRuleId) {
    body = <p className="text-sm">{heldByRuleBody(documentRuleId)}</p>;
  } else if (choice === "series") {
    body = (
      <SeriesStep
        series={series}
        meetingId={meetingId}
        thisHeld={held}
        existingRule={seriesRuleId}
        typedName={typedName}
      />
    );
    if (ready && !seriesRuleId) {
      const deletes = (seriesWould?.documents ?? 0) > 0;
      action = (
        <Button
          type={deletes ? "danger" : "primary"}
          htmlType="button"
          loading={busy}
          disabled={!!seriesWould && !confirmed}
          onClick={() => void addSeries(ready)}
        >
          {deletes ? RULE_WORDS.deleteAndAdd : RULE_WORDS.add}
        </Button>
      );
    }
  }

  return (
    <DialogFrame
      open
      layer="confirm"
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
      // Taken: the row leaves with the next read, and the Library moves the focus.
      onCloseAutoFocus={(event) => {
        if (done.current) event.preventDefault();
      }}
      title={excludeTitle(doc.title, source)}
      description={excludeDescription(source)}
      footer={
        <>
          <CancelButton disabled={busy} />
          {action}
        </>
      }
    >
      <ChoiceGroup label={EXCLUDE_CHOICES_LABEL} value={choice} onChange={pick} options={options} disabled={busy} />
      {body}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** The series choice: its dry run's counts and samples, then the typed confirm when the
 *  rule deletes stored transcripts. */
function SeriesStep({
  series,
  meetingId,
  thisHeld,
  existingRule,
  typedName,
}: {
  series: Series;
  meetingId: string;
  thisHeld: boolean;
  /** The id of the stored rule that already says this; "" when none. */
  existingRule: string;
  typedName: ReactNode;
}) {
  if (series.step === "idle") return null;
  if (series.step === "counting") return <Loading label={countingSeries(meetingId)} />;
  if (series.step === "failed") return <ErrorNote>{series.error}</ErrorNote>;
  const { out, stale } = series;
  if (existingRule) return <p className="text-sm">{ruleAlreadySays(existingRule)}</p>;
  const samples = out.previews[0]?.sample.slice(0, SERIES_SAMPLES) ?? [];
  return (
    <>
      {stale && <Alert state="warning" text={RULE_WORDS.stale} />}
      {seriesBody(meetingId, out.would_delete, thisHeld).map((line) => (
        <p key={line} className="text-sm">
          {line}
        </p>
      ))}
      {samples.length > 0 && <RuleSamples samples={samples} />}
      {out.would_delete && typedName}
    </>
  );
}
