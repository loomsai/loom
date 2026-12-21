/**
 * Adding, checking, syncing, rotating and retiring a namespace's document source, and
 * accepting the loss of the copies an assigned source's held retirement keeps.
 * Loaded on first use, behind `lazy()`, by the Sources list (a repository card's, or the
 * Library's).
 *
 * Check probes the selected links or IDs before Add stores a source, and its answer
 * states who would read the copies: Add waits for a rule this dashboard words. Where the
 * person picks the destination (the Library), every call goes to the pick, and Add reads
 * who can see it once more and adds only when that is what the check's review said. Own
 * connected accounts use the server's caller binding. Shared credentials remain in dialog
 * memory, clear when their provider or account mode changes, and are never displayed. A
 * worker subject's connection, the third account, takes no kind, content or credential:
 * the same dialog shows the assignment's form in place of them, with Review and Save in
 * place of Check and Add, and nothing of it is sent as an add.
 */
import { lazy, type ReactNode, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  addKnowledgeSource,
  checkKnowledgeSource,
  inspectKnowledgeSource,
  removeKnowledgeSource,
  rotateKnowledgeSource,
  syncKnowledgeSourceNow,
  parseKnowledgeSourceLinks,
  type KnowledgeSourceParsedLink,
} from "../api/knowledgeSources";
import { retireEffects } from "../lib/deletedDocuments";
import { ApiError, writeWarning } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { NotAppliedError, notApplied } from "../lib/notApplied";
import { canCallOwnConnections } from "../lib/ownConnections";
import { useStore } from "../lib/state";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { useReadableRepos } from "../lib/readableRepos";
import { useSourceAccount } from "./SourceAccountField";
import { SourceRegistrationFields, type SetField } from "./SourceRegistrationFields";
import { SourceLinkPreview, validateSourceLinkPreview } from "./SourceLinkPreview";
import { SlackAttestation, SlackRefusal } from "./SlackNotice";
import { SlackPrivateChannels, useClassification } from "./SlackPrivateChannels";
import { FIRST_ASK, RemovalAskFields } from "./RemovalAskFields";
import {
  ACCEPT_ABSENT_IGNORED,
  ACCEPT_ABSENT_SUBMIT,
  acceptAbsentDescription,
  acceptAbsentOnly,
  acceptAbsentRequested,
  acceptAbsentTitle,
  accessRuleWords,
  actorScope,
  ASSIGN_WORDS,
  CHANNEL_SHORT,
  channelLabel,
  channelName,
  copiesWords,
  credentialLabel,
  emptyAssignmentDraft,
  emptySourceForm,
  formFollowStore,
  isRequesterInvalid,
  KIND_FORM,
  KIND_OPTIONS,
  missingScopeLine,
  normalisedName,
  NOTHING_CHANGED,
  notRemovedForGoodMessage,
  probeCount,
  REMOVAL_WORDS,
  removedForGoodMessage,
  retiredMessage,
  retireRetentionLines,
  sharedOnlyKind,
  slackFollowOnly,
  slackFormChange,
  SOURCE_ADD_LABELS,
  SOURCE_FIELD_THEN,
  STORE_WORDS,
  slackRefusalLines,
  SLACK_PRIVATE_ABOUT,
  sourceAddSent,
  sourceFormFingerprint,
  sourceFormProblems,
  sourceFormTouched,
  sourceLinks,
  sourceNameProblem,
  syncRequestWords,
  WORKER_CONTROL_UNSERVED,
  type AccessRule,
  type AssignmentDraft,
  type KnowledgeSource,
  type KnowledgeSourceChannel,
  type KnowledgeSourceCheckResult,
  type KnowledgeSourceProbe,
  type PendingChange,
  type PlaceNoun,
  type RemovalAsk,
  type SourceForm,
  type WorkerKind,
} from "../lib/knowledgeSources";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui/Alert";
import { Loading } from "../components/ui/Loading";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

// The form of a worker subject's connection, fetched when that account is chosen.
const AssignedSourceCreate = lazy(() =>
  import("./AssignedSourceEdit").then((m) => ({ default: m.AssignedSourceCreate })),
);

interface DialogProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
}

/** What a probe found: the count and up to five titles, then what the caller adds to
 *  the same announcement. */
function ProbeResult({
  probe,
  lead,
  connected = false,
  slack = false,
  before,
  children,
}: {
  probe: KnowledgeSourceProbe;
  lead: string;
  connected?: boolean;
  /** A slack source's probe: its channels, never documents. */
  slack?: boolean;
  /** What the review says ahead of the probe: where the copies go and through which account. */
  before?: ReactNode;
  children?: ReactNode;
}) {
  if (slack)
    return (
      <div className="text-sm space-y-1" role="status">
        {before}
        <SlackChannels probe={probe} lead={lead} />
        {children}
      </div>
    );
  return (
    <div className="text-sm space-y-1" role="status">
      {before}
      <p>
        {!connected
          ? `${lead} ${probeCount(probe)}.`
          : probe.checked
            ? `Access checked for ${probe.checked}${probe.sampled ? " sampled" : ""} ${probe.checked === 1 ? "item" : "items"}. This check does not import documents.`
            : // Another person's source: the server checks the connection, never its owner's items.
              "The owner's connection was accepted. Only the owner's own check reads their items."}
      </p>
      {!connected && probe.sample.length > 0 && (
        <ul className="list-disc pl-5 text-xs text-text-muted" aria-label="Sample documents">
          {probe.sample.map((t, i) => (
            // Titles can repeat, so the position is the key.
            <li key={i} className="break-words">
              {t}
            </li>
          ))}
        </ul>
      )}
      {!connected && missingScopeLine(probe) && <p className="text-xs text-text-muted">{missingScopeLine(probe)}</p>}
      {children}
    </div>
  );
}

/** What a slack probe found of a new source's channels: each one the token reads, then
 *  what a token without the scopes that name people cannot do. */
function SlackChannels({ probe, lead }: { probe: KnowledgeSourceProbe; lead: string }) {
  const channels = probe.channels ?? [];
  const names = channels.map(channelName);
  const scope = missingScopeLine(probe);
  return (
    <>
      <p>
        {names.length === 1 ? `${lead} ${names[0]}.` : `${lead} ${names.length} channels: ${names.join(", ")}.`} Loom
        reads no message until the source is added.
      </p>
      <ul className="list-disc pl-5 text-xs text-text-muted" aria-label="Channels">
        {channels.map((c) => (
          <li key={c.id} className="break-words">
            {channelLabel(c)}
          </li>
        ))}
      </ul>
      {scope && <p className="text-xs text-text-muted">{scope}</p>}
    </>
  );
}

/** A stored slack source's check: each channel's status, with a warning above the list
 *  when any cannot be read. */
function SlackCheck({ result }: { result: KnowledgeSourceCheckResult }) {
  const channels: KnowledgeSourceChannel[] = result.channels ?? [];
  const unread = channels.filter((c) => c.status !== "ok").length;
  const scope = missingScopeLine(result);
  return (
    <div className="text-sm space-y-1" role="status">
      {unread === 0 ? (
        <p>Reachable: {channels.length === 1 ? "1 channel" : `${channels.length} channels`}, all readable.</p>
      ) : (
        <Alert state="warning" text={`${unread} of ${channels.length} channels cannot be read.`} />
      )}
      <ul className="list-disc pl-5 text-xs text-text-muted" aria-label="Channels">
        {channels.map((c) => (
          <li key={c.id} className="break-words">
            {unread === 0 ? channelName(c) : `${channelName(c)}: ${CHANNEL_SHORT[c.status] ?? c.status}`}
          </li>
        ))}
      </ul>
      {scope && <p className="text-xs text-text-muted">{scope}</p>}
    </div>
  );
}

/** A kind as the form's Kind choice names it. */
function kindChoice(kind: SourceForm["kind"]): string {
  return KIND_OPTIONS.find((o) => o.value === kind)?.label ?? kind;
}

/** What reading a destination's audience again for Add answered. */
export type AudienceConfirmed = { kind: "same" } | { kind: "changed" } | { kind: "failed"; words: string };

/** Where the copies go, when the person chooses it in the dialog. The view that mounts the
 *  dialog owns the pick and its reads; the dialog sends every call to the pick and adds
 *  only to the one its check answered for. */
export interface SourceDestination {
  /** The select and the lines under it. */
  field: ReactNode;
  /** The collection or namespace picked; null for none. */
  namespace: string | null;
  title: string;
  noun: PlaceNoun;
  /** Who can see the pick, as the review says it; "" until it is read. */
  who: string;
  /** What the audience read holds: a check answers for one stamp. */
  stamp: string;
  /** The pick's audience is read and the place takes sources. */
  ready: boolean;
  /** The caller administers the pick: only then a shared credential or a recording is theirs to add. */
  admin: boolean;
  /** What My connected account needs on the pick that the caller lacks; "" when nothing is known to be missing. */
  hint: string;
  /** Reads the audience again and compares it with `stamp`. */
  confirm: () => Promise<AudienceConfirmed>;
  /** The pick an add was sent to and has not answered, which the dialog sets for that long:
   *  whether it holds a source is not known. Null with none. */
  adding: { current: string | null };
  /** Shown in place of the form, with no Check or Add: whether this deployment adds
   *  sources is still read, or it adds none. */
  closed?: ReactNode;
}

type AddSourceProps = DialogProps & {
  label: string;
  /** What the copy calls the place the source is added to. */
  noun: PlaceNoun;
  /** `to`: with a `destination`, where the source was added. `shared`: the stored source's
   *  answer says everyone who can see that place reads the copies. `complete`: false when
   *  the server stored the source without a field the form sent, which the dialog says,
   *  so the caller shows no success. */
  onAdded: (
    name: string,
    to: { namespace: string; title: string } | undefined,
    shared: boolean,
    complete: boolean,
  ) => void;
  /** A source was assigned to a worker subject. `answered`: the server answered the save;
   *  false when its answer was lost, so the source may or may not be stored. */
  onAssigned?: (name: string, to: { namespace: string; title: string } | undefined, answered: boolean) => void;
  allowShared?: boolean;
  /** The person picks where the copies go; without it the place is fixed to `namespace`. */
  destination?: SourceDestination;
  /** `knowledge.source.list`'s `slack_private_channels`: a slack source may read private
   *  channels of a restricted place. */
  slackPrivateChannels?: boolean;
};

export function AddSourceDialog(props: AddSourceProps) {
  const scope = useStore(actorScope);
  // A pick changes who administers the place, and the form outlives the pick.
  const shared = props.destination ? null : props.allowShared;
  return <SourceRegistration key={JSON.stringify([props.org, props.namespace, shared, scope])} {...props} />;
}

function SourceRegistration({
  open,
  onOpenChange,
  org,
  namespace: openedFrom,
  label,
  noun: openedNoun,
  onAdded,
  onAssigned,
  allowShared: fixedShared = true,
  destination,
  slackPrivateChannels = false,
}: AddSourceProps) {
  const allowShared = destination ? destination.admin : fixedShared;
  const noun = destination?.noun ?? openedNoun;
  // Every call goes to the pick; with none, no call is sent.
  const namespace = destination ? (destination.namespace ?? "") : openedFrom;
  const whoami = useStore((s) => s.whoami);
  const mounted = useMounted();
  const actor = actorScope(useStore.getState());
  const current = () => mounted.current && actor === actorScope(useStore.getState());
  const running = useRef(false);
  const previewRequest = useRef<AbortController | null>(null);
  useEffect(() => () => previewRequest.current?.abort(), []);
  const [form, setForm] = useState<SourceForm>(() => {
    const f = emptySourceForm();
    return !allowShared || (whoami?.org === org && canCallOwnConnections(whoami))
      ? { ...f, credentialMode: "connected", inputMode: "links" }
      : f;
  });
  const connected = form.credentialMode === "connected";
  const worker = form.credentialMode === "worker";
  // A worker subject's connection: what is typed for it is held here, so a switch of
  // account and back keeps it, and so is its call in flight, which locks the fields above
  // the form and, while it saves, the dialog.
  const [draft, setDraft] = useState<AssignmentDraft>(emptyAssignmentDraft);
  const [assigning, setAssigning] = useState<"reviewing" | "saving" | null>(null);
  // What a save that left the dialog open said, for the one render after it. A pick that
  // stopped being administered while the save was in flight withdraws the choice in that
  // render, and the dialog then says it in the form's place.
  const [saveSaid, setSaveSaid] = useState<string | null>(null);
  const onAssigning = useCallback((phase: "reviewing" | "saving" | null, said?: string) => {
    setAssigning(phase);
    setSaveSaid(said ?? null);
  }, []);
  // Where the form puts Review and Save.
  const [assignFooter, setAssignFooter] = useState<HTMLSpanElement | null>(null);
  const closed = destination?.closed ?? null;
  // No form, so no account to read for it.
  const account = useSourceAccount(
    org,
    form.kind === "recording" || form.kind === "slack" ? null : form.kind,
    connected && closed === null,
  );
  // A shared source's documents may describe a repository the person reads.
  const repos = useReadableRepos(org, form.credentialMode === "shared");
  // The rule is kept with the check that answered it: null when the server stated none.
  const [checked, setChecked] = useState<{
    fingerprint: string;
    probe: KnowledgeSourceProbe;
    rule: AccessRule | null;
    /** A slack source: the notice to post and its channels as probed. */
    notice: string;
    channels: KnowledgeSourceChannel[];
  } | null>(null);
  // A refused slack check or add, one line per channel or reason.
  const [refusal, setRefusal] = useState<string[] | null>(null);
  // A Check whose form or account changed before it answered is dropped, and says so.
  const [dropped, setDropped] = useState(false);
  // Add found another audience on the destination than the check saw: nothing was added.
  const [audienceChanged, setAudienceChanged] = useState(false);
  // The pick, by title, that took the shared credential or the worker subject's connection
  // back: the caller does not administer it. `recording`: the kind went with it. `worker`:
  // the account was the worker subject's connection.
  const [withdrawn, setWithdrawn] = useState<{
    title: string;
    kind: SourceForm["kind"] | null;
    worker: boolean;
  } | null>(null);
  const checkButton = useRef<HTMLSpanElement>(null);
  const [preview, setPreview] = useState<{
    fingerprint: string;
    links: KnowledgeSourceParsedLink[];
    valid: boolean;
  } | null>(null);
  const [busy, setBusy] = useState<"check" | "add" | null>(null);
  const [error, setError] = useState<string | null>(null);
  // An add an older server stored without some of the fields it was sent: the source
  // exists, so the dialog says what it lacks and offers Close, never Add again.
  const [addedWithout, setAddedWithout] = useState<NotAppliedError | null>(null);
  const set: SetField = (key, value) => {
    // The credential and last error belong to the kind and account mode they were entered for.
    const switched = (key === "kind" && value !== form.kind) || key === "credentialMode";
    if (switched) {
      setError(null);
      setRefusal(null);
      setWithdrawn(null);
    }
    // A slack statement never outlives the channels, window or notice it was given for.
    setForm((f) =>
      slackFormChange(f, {
        ...f,
        [key]: value,
        ...(switched ? { credential: "" } : {}),
        ...(key === "kind" && sharedOnlyKind(String(value)) ? { credentialMode: "shared" } : {}),
      }),
    );
  };
  // A pick the caller does not administer withdraws the shared credential, and with it a
  // recording, which has no other account, or the worker subject's connection: the form
  // falls back to their own connected account and keeps its name, its links and what was
  // typed for the worker subject. A save in flight is waited for: its form reports a saved
  // source, and what a save that saved none said stays as the dialog's error.
  const picked = destination?.namespace ?? null;
  const withdrawnOn =
    destination && picked !== null && !allowShared && !connected && assigning !== "saving" ? destination.title : null;
  // A kind that has no other account goes with the shared credential.
  const sharedOnly = sharedOnlyKind(form.kind) ? form.kind : null;
  useEffect(() => {
    if (withdrawnOn === null) return;
    setForm((f) => ({
      ...f,
      kind: sharedOnlyKind(f.kind) ? emptySourceForm().kind : f.kind,
      credentialMode: "connected",
      credential: "",
      membersNotified: false,
    }));
    setError(saveSaid);
    setRefusal(null);
    setWithdrawn({ title: withdrawnOn, kind: sharedOnly, worker });
  }, [withdrawnOn, sharedOnly, worker, saveSaid]);
  // Wherever the choice stays, the form says it itself.
  useEffect(() => {
    if (saveSaid !== null) setSaveSaid(null);
  }, [saveSaid]);
  useEffect(() => {
    // The line belongs to the pick whose audience changed.
    setAudienceChanged(false);
  }, [picked]);
  // Once the failed Add has let go of the buttons, Check is where the person goes next.
  useEffect(() => {
    if (audienceChanged && busy === null) checkButton.current?.querySelector("button")?.focus();
  }, [audienceChanged, busy]);
  // A worker subject's connection has no kind and no credential: only the name is the
  // add form's to check, once it holds text.
  const problems = worker ? [sourceNameProblem(form.name)].filter(Boolean) : sourceFormProblems(form);
  const problemsShown = worker ? form.name !== "" : sourceFormTouched(form);
  // The dialog's key resets it for another caller or place; this covers the form, the
  // account, and the picked destination with the audience read on it.
  const fingerprint = JSON.stringify([
    sourceFormFingerprint(form),
    connected ? account.stamp : "shared",
    ...(destination ? [destination.namespace, destination.stamp] : []),
  ]);
  const destinationReady = !destination || (destination.namespace !== null && destination.ready);
  const accountReady = !connected || account.ready;
  const currentFingerprint = useRef(fingerprint);
  currentFingerprint.current = fingerprint;
  const usesLinks = form.inputMode === "links" && !sharedOnlyKind(form.kind);
  const previewReady = !usesLinks || (preview?.fingerprint === fingerprint && preview.valid);
  // The check answered for the form, account and destination as they are now.
  const answered =
    checked !== null && checked.fingerprint === fingerprint && accountReady && previewReady && destinationReady;
  const rule = accessRuleWords(checked?.rule, noun);
  // Add also needs the answer to state who reads the copies, in a policy this dashboard words.
  const passed = answered && rule.stated;
  // A slack source also needs the person's statement that each channel's members were
  // told, given for the notice this check answered; one that follows channels by name and
  // names none needs none, as nothing of a followed channel is read before its notice is
  // confirmed.
  const slack = form.kind === "slack";
  const followOnly = slackFollowOnly(form);
  // Private channels: offered on a fixed place the deployment allows them on, once
  // `namespace.get` answers it restricted; namespace access also needs the audience statement.
  const classification = useClassification(
    org,
    namespace,
    slackPrivateChannels && !destination && slack && form.credentialMode === "shared",
  );
  const privateOffered = classification === "restricted";
  useEffect(() => {
    if (!privateOffered && (form.privateChannels !== "" || form.audienceAttested))
      setForm((f) => slackFormChange(f, { ...f, privateChannels: "", audienceAttested: false }));
  }, [privateOffered, form.privateChannels, form.audienceAttested]);
  const audience = form.privateChannels !== "namespace" || form.audienceAttested;
  const attested = !slack || ((followOnly || (form.membersNotified && !!checked?.notice)) && audience);

  // After an add that asked to delete what Zoom deleted: the source read back, and a note
  // when it does not, after the dialog closed. A failed read says nothing.
  const followStoreRead = async (name: string) => {
    try {
      const d = await inspectKnowledgeSource({ org, namespace }, name);
      if (d.follow_store !== true) toast(STORE_WORDS.notApplied, "info");
    } catch {
      // the row shows the source as it is
    }
  };

  const run = async (dryRun: boolean) => {
    // An add reads every account but the connected one as a shared credential: nothing of
    // a worker subject's connection is sent as one.
    if (worker) return;
    if (!current() || running.current || problems.length || !accountReady || !destinationReady) return;
    if (!dryRun && (!passed || !attested)) return;
    running.current = true;
    setBusy(dryRun ? "check" : "add");
    setError(null);
    setRefusal(null);
    setDropped(false);
    setAudienceChanged(false);
    const controller = new AbortController();
    if (dryRun) {
      setChecked(null);
      setPreview(null);
    }
    try {
      if (!dryRun && destination) {
        // Who can see the destination is read again: the source is added only where the
        // audience is the one the check and its review described, which the fingerprint
        // that passed holds as the destination's stamp.
        const audience = await destination.confirm();
        if (!current()) return;
        if (audience.kind !== "same") {
          setChecked(null);
          if (audience.kind === "changed") setAudienceChanged(true);
          else setError(audience.words);
          return;
        }
      }
      if (dryRun && usesLinks) {
        const selected = sourceLinks(form.links);
        previewRequest.current = controller;
        const parsed = await parseKnowledgeSourceLinks({ org, namespace }, selected, { signal: controller.signal });
        if (!current()) return;
        if (currentFingerprint.current !== fingerprint) {
          setDropped(true);
          return;
        }
        const { matches, problems } = validateSourceLinkPreview(parsed.links, form.kind, selected);
        if (matches) setPreview({ fingerprint, links: parsed.links, valid: problems.length === 0 });
        if (problems.length) {
          setError(problems.join(" "));
          return;
        }
      }
      // Sent from here: until it answers, whether this pick holds a source is not known.
      if (!dryRun && destination) destination.adding.current = namespace;
      const out = await addKnowledgeSource({ org, namespace }, form, dryRun);
      if (!current()) return;
      if (dryRun && currentFingerprint.current !== fingerprint) {
        setDropped(true);
        return;
      }
      if (dryRun)
        setChecked({
          fingerprint,
          probe: out.probe,
          rule: out.access_rule ?? null,
          notice: out.notice ?? "",
          channels: out.channels ?? out.probe.channels ?? [],
        });
      else {
        const shared = out.access_rule?.reader_policy === "collection_wide";
        // A server a release behind adds the source without the fields it does not read.
        const missed = notApplied(out, sourceAddSent(form));
        const to = destination ? { namespace, title: destination.title } : undefined;
        onAdded(out.name, to, shared, missed.length === 0);
        // It also drops `retention.follow_store` without naming it (the key is nested): the
        // reloaded source says whether it follows Zoom's deletions.
        if (!missed.includes("retention") && formFollowStore(form)) void followStoreRead(out.name);
        if (missed.length) {
          // A source kept without its retention or its links switch holds what the person
          // asked to delete or keep private: a failure, not a warning.
          setAddedWithout(
            new NotAppliedError("knowledge.source.add", missed, {
              governance: missed.includes("retention") || missed.includes("recording_links"),
              stored: "Added",
              labels: SOURCE_ADD_LABELS,
              then: SOURCE_FIELD_THEN,
            }),
          );
          return;
        }
        onOpenChange(false);
      }
    } catch (e) {
      if (!current()) return;
      if (dryRun && currentFingerprint.current !== fingerprint) {
        setDropped(true);
        return;
      }
      // A refused add preserves the draft; it never switches account or content.
      if (dryRun) setChecked(null);
      const lines = slack ? slackRefusalLines(e) : null;
      if (lines) setRefusal(lines);
      else setError(humanizeError(e));
    } finally {
      running.current = false;
      if (!dryRun && destination) destination.adding.current = null;
      if (previewRequest.current === controller) previewRequest.current = null;
      if (mounted.current) setBusy(null);
    }
  };

  const title = destination ? "Add a document source" : `Add a document source · ${label}`;
  if (addedWithout !== null)
    return (
      <DialogFrame
        open={open}
        onOpenChange={onOpenChange}
        width={560}
        title={title}
        footer={<CancelButton label="Close" />}
      >
        {addedWithout.governance ? (
          <ErrorNote>{addedWithout.message}</ErrorNote>
        ) : (
          <Alert role="status" state="warning" text={addedWithout.message} />
        )}
      </DialogFrame>
    );

  // The same frame as the form, so the dialog stays open, with its opener, when the form shows.
  if (closed !== null)
    return (
      <DialogFrame
        open={open}
        onOpenChange={onOpenChange}
        width={560}
        title="Add a document source"
        footer={<CancelButton label="Close" />}
      >
        {closed}
      </DialogFrame>
    );

  return (
    <DialogFrame
      open={open}
      onOpenChange={(v) => {
        // A pending Add or Save cannot be dismissed: its answer reports the stored source.
        if (v || (busy !== "add" && assigning !== "saving")) onOpenChange(v);
      }}
      width={560}
      title={title}
      description={
        worker
          ? ASSIGN_WORDS.about
          : connected
            ? "Choose your account and the content to keep in this destination."
            : slack && form.privateChannels
              ? SLACK_PRIVATE_ABOUT
              : KIND_FORM[form.kind].about
      }
      footer={
        worker ? (
          <>
            <CancelButton disabled={assigning === "saving"} />
            <span key="assign" ref={setAssignFooter} className="contents" />
          </>
        ) : (
          <>
            <CancelButton disabled={busy === "add"} />
            <span ref={checkButton} className="contents">
              <Button
                type="secondary"
                htmlType="button"
                loading={busy === "check"}
                disabled={busy !== null || problems.length > 0 || !accountReady || !destinationReady}
                onClick={() => void run(true)}
              >
                Check
              </Button>
            </span>
            <Button
              type="primary"
              htmlType="button"
              loading={busy === "add"}
              disabled={busy !== null || !passed || !attested}
              onClick={() => void run(false)}
            >
              Add source
            </Button>
          </>
        )
      }
    >
      <SourceRegistrationFields
        form={form}
        set={set}
        label={label}
        noun={noun}
        account={account}
        busy={busy !== null || assigning !== null}
        allowShared={allowShared}
        destination={destination}
        repos={repos}
        slackPrivate={
          <SlackPrivateChannels
            form={form}
            set={set}
            namespace={namespace}
            title={label}
            classification={classification}
          />
        }
      />
      {worker && (
        <Suspense fallback={<Loading layout="inline" label="Loading the form" />}>
          <AssignedSourceCreate
            org={org}
            namespace={namespace}
            name={form.name}
            noun={noun}
            draft={draft}
            onDraft={setDraft}
            destination={destination}
            destinationReady={destinationReady}
            phase={assigning}
            onPhase={onAssigning}
            footer={assignFooter}
            onAssigned={onAssigned}
            onOpenChange={onOpenChange}
          />
        </Suspense>
      )}
      {withdrawn !== null && (
        <p className="text-xs text-text-muted" role="status">
          {withdrawn.worker
            ? ASSIGN_WORDS.withdrawn(withdrawn.title)
            : `Only an admin of ${withdrawn.title} adds a source with a shared credential there${
                withdrawn.kind
                  ? `, the only account for ${kindChoice(withdrawn.kind)}: the kind is now ${kindChoice(emptySourceForm().kind)}, `
                  : ": "
              }the account is now My connected account, and the typed credential was cleared.`}
        </p>
      )}
      {destination && picked === null && (
        <p className="text-xs text-text-muted" role="status">
          Pick where the copies go.
        </p>
      )}
      {problems.length > 0 && problemsShown && (
        <ul
          className="text-xs text-text-muted list-disc pl-5"
          aria-label={worker ? ASSIGN_WORDS.beforeReviewing : "Before checking"}
        >
          {problems.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
      {/* Nothing of a check is shown under a worker subject's connection, which has none. */}
      {!worker && checked && answered && (
        <ProbeResult
          connected={connected}
          slack={slack}
          probe={slack ? { ...checked.probe, channels: checked.channels } : checked.probe}
          lead={slack ? KIND_FORM.slack.reads : `${KIND_FORM[form.kind].reads}: ${normalisedName(form.name)} lists`}
          before={
            destination && (
              <>
                <p>
                  Destination: <strong>{destination.title}</strong>
                </p>
                <p>{destination.who}</p>
                <p>
                  Account: {connected ? account.entry?.account_email || "My connected account" : "Shared credential"}
                </p>
              </>
            )
          }
        >
          {/* Who would read the copies, as this check's answer states it. */}
          {rule.stated && destination && <p>Of the people who can see {destination.title}:</p>}
          {rule.stated &&
            [rule.policy, ...rule.limits, rule.later].filter(Boolean).map((line) => <p key={line}>{line}</p>)}
        </ProbeResult>
      )}
      {/* The notice to post and the statement that it was, for the form this check passed. */}
      {!worker && slack && !followOnly && checked && answered && rule.stated && (
        <SlackAttestation
          notice={checked.notice}
          names={checked.channels.map(channelName)}
          contact={form.contact}
          days={Number(form.backfillDays)}
          checked={form.membersNotified}
          onChange={(v) => set("membersNotified", v)}
          disabled={busy !== null}
        />
      )}
      {!worker && answered && !rule.stated && (
        <p className="text-xs text-text-muted" role="status">
          This server did not say who can read the copies, so the source cannot be added yet. Check again in a moment.
        </p>
      )}
      {!worker && audienceChanged && destination && (
        <p className="text-xs text-text-muted" role="status">
          Who can see {destination.title} changed since the check. Nothing was added: check again.
        </p>
      )}
      {/* A pick that left the list took its check with it: the destination says so. */}
      {!worker && (!destination || picked !== null) && ((checked && !answered) || (dropped && !checked)) && (
        <p className="text-xs text-text-muted" role="status">
          {!accountReady
            ? account.expired
              ? "Your session ended: sign in again, then check again."
              : "Your account could not be confirmed: refresh it, then check again."
            : destination
              ? "The account, destination or form changed since the check: check again."
              : "The account or form changed since the check: check again."}
        </p>
      )}
      {!worker && preview?.fingerprint === fingerprint && (
        <SourceLinkPreview links={preview.links} expectedKind={form.kind} />
      )}
      {refusal && <SlackRefusal lines={refusal} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function CheckSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  connected = false,
  kind = "",
}: DialogProps & { name: string; connected?: boolean; kind?: string }) {
  const [result, setResult] = useState<KnowledgeSourceCheckResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      setResult(null);
      setError(null);
      try {
        const r = await checkKnowledgeSource({ org, namespace }, name, { signal });
        if (live()) setResult(r);
      } catch (e) {
        if (live()) setError(humanizeError(e));
      }
    },
    [org, namespace, name, nonce],
  );
  const running = result === null && error === null;
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Check ${name}`}
      description="Checks access to this source; nothing is imported."
      footer={
        <>
          <CancelButton label="Close" />
          <Button type="secondary" htmlType="button" disabled={running} onClick={() => setNonce((n) => n + 1)}>
            Check again
          </Button>
        </>
      }
    >
      {running && <Loading layout="inline" label="Checking the source" />}
      {result?.reachable &&
        (kind === "slack" ? (
          <SlackCheck result={result} />
        ) : (
          <ProbeResult connected={connected} probe={result} lead="Reachable: it lists" />
        ))}
      {result && !result.reachable && <Alert state="warning" text={result.summary || "The source is unreachable."} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** A refused refresh in words. `SOURCE_WORKER_OWNED` on a worker source is the answer of a
 *  replica that does not refresh one yet; any other refusal keeps the server's words. */
function workerSourceError(e: unknown, worker: WorkerKind | null): string {
  return worker && e instanceof ApiError && e.code === "SOURCE_WORKER_OWNED"
    ? WORKER_CONTROL_UNSERVED
    : humanizeError(e);
}

export function SyncNowDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  worker = null,
  onRequested,
}: DialogProps & {
  name: string;
  /** The kind of a worker source: a worker subject syncs an assigned one, and a source
   *  worker's registration has no listing, so the server ignores `full` for it. */
  worker?: WorkerKind | null;
  onRequested: () => void;
}) {
  const [full, setFull] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const listed = worker !== "registered";
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await syncKnowledgeSourceNow({ org, namespace }, name, listed && full);
      // The answer's word for a worker source's copies follows the start.
      toast([syncRequestWords(out, worker), copiesWords(out)].filter(Boolean).join(" "), "ok");
      onRequested();
      onOpenChange(false);
    } catch (e) {
      setError(workerSourceError(e, worker));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Sync ${name} now`}
      // A registration's request waits for its turn in the pass and moves it ahead of no other.
      description={
        listed
          ? "Records a request: this source is the next one Loom syncs. Nothing is fetched while you wait."
          : "Records a request: Loom reads every selected resource again at this source's next turn. Nothing is fetched while you wait."
      }
      footer={
        <>
          <CancelButton />
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void submit()}>
            Request sync
          </Button>
        </>
      }
    >
      {listed && (
        <Checkbox
          label="List every document, not only those changed since the last sync"
          checked={full}
          onCheckedChange={(v) => setFull(v === true)}
        />
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** A refused acceptance in words. The server takes one only from the subject that
 *  assigned the source and from a platform admin, and says so by its code. Any other
 *  refusal ends "Nothing was changed." when the request cannot have been recorded: a lost
 *  connection, a timeout and a failure the server did not mark retryable keep their own
 *  warning and claim nothing, and the unserved sentence already begins "Not changed:". */
function acceptAbsentError(e: unknown, managedBy: string): string {
  const code = e instanceof ApiError ? e.code : "";
  if (code === "SOURCE_MANAGED_BY_REGISTRANT") return `${acceptAbsentOnly(managedBy)} ${NOTHING_CHANGED}`;
  const words = workerSourceError(e, "assigned");
  return writeWarning(e) || code === "SOURCE_WORKER_OWNED" ? words : `${words} ${NOTHING_CHANGED}`;
}

/** Accepts the loss of the copies an assigned source's held retirement keeps: a request
 *  for a full sync that retires every copy the source no longer lists. It names how many
 *  copies go, as the list row counted them when the dialog opened, and sends once per
 *  press. */
export function AcceptAbsentDialog({
  open,
  onOpenChange,
  org,
  namespace,
  source,
  onRequested,
}: DialogProps & {
  /** The assigned source's list entry. */
  source: KnowledgeSource;
  /** The server recorded a request: the list is read again. */
  onRequested: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The server that answered did not read the acceptance and recorded a plain full request.
  const [ignored, setIgnored] = useState(false);
  const { name } = source;
  const submit = async () => {
    setBusy(true);
    setError(null);
    setIgnored(false);
    try {
      const out = await syncKnowledgeSourceNow({ org, namespace }, name, true, true);
      // A server a release behind retires nothing: no success is reported, and the row is
      // read again for the request it did record.
      const accepted = !out.ignored_args?.includes("accept_absent");
      if (accepted) toast(acceptAbsentRequested(name), "ok");
      else setIgnored(true);
      onRequested();
      if (accepted) onOpenChange(false);
    } catch (e) {
      setError(acceptAbsentError(e, source.managed_by ?? ""));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={acceptAbsentTitle(source.sync)}
      description={acceptAbsentDescription(name, source.sync)}
      footer={
        <>
          <CancelButton />
          <Button type="danger" htmlType="button" loading={busy} onClick={() => void submit()}>
            {ACCEPT_ABSENT_SUBMIT}
          </Button>
        </>
      }
    >
      {ignored && <Alert role="alert" state="warning" text={ACCEPT_ABSENT_IGNORED} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function RotateSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  kind,
  onRotated,
}: DialogProps & { name: string; kind: string; onRotated: () => void }) {
  const [credential, setCredential] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await rotateKnowledgeSource({ org, namespace }, name, credential.trim());
      onRotated();
      onOpenChange(false);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Rotate the credential · ${name}`}
      description="The new key is checked against the source before it replaces the old one; a key that fails changes nothing."
      footer={
        <>
          <CancelButton />
          <Button
            type="primary"
            htmlType="button"
            loading={busy}
            disabled={!credential.trim()}
            onClick={() => void submit()}
          >
            Rotate
          </Button>
        </>
      }
    >
      <PasswordField
        label={credentialLabel(kind)}
        value={credential}
        autoComplete="new-password"
        onChange={setCredential}
        autoFocus
      />
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function RetireSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  enabled,
  access,
  worker = null,
  documentsOnHold,
  retentionDays = 0,
  pendingChanges = [],
  onRetired,
}: DialogProps & {
  name: string;
  enabled: boolean;
  access: KnowledgeSource["access"];
  /** The kind of a worker source: its copies always go with it, whatever the request asks. */
  worker?: WorkerKind | null;
  /** Its documents a legal hold preserves, as the list answers a namespace admin; absent
   *  for anyone else. */
  documentsOnHold?: number | null;
  /** Its retention and the changes that delete its documents once their hour has passed,
   *  as the list answers them: retiring it without its documents ends both. */
  retentionDays?: number;
  pendingChanges?: readonly PendingChange[];
  onRetired: () => void;
}) {
  const [typed, setTyped] = useState("");
  // Whether its documents are removed for good too, and why and who asked.
  const [forGood, setForGood] = useState(false);
  const [asked, setAsked] = useState<RemovalAsk>(FIRST_ASK);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A mirrored or worker source's copies go with it either way, restorably without
  // `forGood`; a namespace source's stay unless they are removed for good.
  const always = access === "mirrored" || worker !== null;
  const retireDocuments = always || forGood;
  // What retiring its documents does to the decisions mined from them, read as it opens; a
  // failed read says nothing of them.
  const [decisions, setDecisions] = useState("");
  useAbortableEffect(
    async (signal, live) => {
      if (!open) return;
      const got = await inspectKnowledgeSource({ org, namespace }, name, { signal }).catch(() => null);
      if (live()) setDecisions(retireEffects(got?.decisions));
    },
    [open, org, namespace, name],
  );
  const description =
    worker === "assigned"
      ? "Loom stops syncing this source and removes the copies it wrote. Every reader of the namespace reads them until then."
      : worker === "registered"
        ? "Loom stops reading this source. Its stored copies, which only its owner reads, are removed."
        : access === "mirrored"
          ? `Loom stops pulling from this source. Mirrored copies are always queued for retirement. Only this source's imported copies are retired over future sync passes${enabled ? "." : "; retirement waits until sync is on."}`
          : access === "namespace"
            ? "Loom stops pulling from the source and clears any credential it stored. The documents it wrote stay unless you remove them for good."
            : "Loom stops pulling from this source. Its stored access mode is one this dashboard does not know: imported copies may be retired even if you leave the removal unchecked.";
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await removeKnowledgeSource({ org, namespace }, name, typed.trim(), forGood ? asked : null);
      // A worker source's answer words its copies; an answer without the word, as of any
      // other source, keeps the sentence its kind and access give. An assigned source's
      // answer counts the copies still live, which says more than `retiring`.
      const said = worker === "assigned" && out.copies === "retiring" ? "" : copiesWords(out);
      // A server a release behind retires the documents restorably: never said to be gone.
      const behind = forGood && notApplied(out, ["reason", "requester"]).length > 0;
      const retired = behind
        ? notRemovedForGoodMessage(name)
        : forGood
          ? removedForGoodMessage(name, out)
          : said
            ? `Retired ${name}. ${said}`
            : retiredMessage(name, out.documents_pending, enabled, access, worker === "assigned");
      toast(withKept(retired, out.documents_on_hold ?? 0, documentsOnHold != null), behind ? "error" : "ok");
      onRetired();
      onOpenChange(false);
    } catch (e) {
      setError(isRequesterInvalid(e) ? REMOVAL_WORDS.requesterInvalid : humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Retire ${name}?`}
      description={description}
      footer={
        <>
          <CancelButton />
          <Button
            type="danger"
            htmlType="button"
            loading={busy}
            disabled={typed.trim() !== name}
            onClick={() => void submit()}
          >
            Retire source
          </Button>
        </>
      }
    >
      {/* A worker source's copies go with it, as its kind says above. */}
      {worker === null && (
        <Checkbox label={REMOVAL_WORDS.forGood} checked={forGood} onCheckedChange={(v) => setForGood(v === true)} />
      )}
      {forGood && (
        <>
          <p className="text-sm text-text-muted">{REMOVAL_WORDS.forGoodBody}</p>
          <RemovalAskFields value={asked} onChange={setAsked} disabled={busy} />
        </>
      )}
      {/* What a restorable retirement does to the decisions; a removal for good restores nothing. */}
      {retireDocuments && !forGood && decisions && <p className="text-sm text-text-muted">{decisions}</p>}
      {/* The documents stay: the retention that would have deleted them ends with the source. */}
      {!retireDocuments &&
        retireRetentionLines(retentionDays, pendingChanges).map((line) => (
          <p key={line} className="text-sm text-text-muted">
            {line}
          </p>
        ))}
      <TextField
        label={
          <>
            Type <span className="font-mono">{name}</span> to confirm
          </>
        }
        value={typed}
        autoComplete="off"
        onChange={setTyped}
        autoFocus
      />
      {retireDocuments && documentsOnHold != null && documentsOnHold > 0 && (
        <Alert
          state="warning"
          text={`${documentsOnHold.toLocaleString()} ${documentsOnHold === 1 ? "document is" : "documents are"} on legal hold; ${documentsOnHold === 1 ? "it stays" : "they stay"} until the hold is released.`}
        />
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** A retirement's message, then the documents a legal hold keeps, which its answer counts:
 *  an admin, who sees the holds, reads them as on legal hold; anyone else as preserved by
 *  a namespace admin. */
function withKept(said: string, held: number, admin: boolean): string {
  if (held <= 0) return said;
  const what = `${held.toLocaleString()} ${held === 1 ? "document" : "documents"}`;
  const by = admin ? "on legal hold" : "preserved by a namespace admin";
  return `${said}${said.endsWith(".") ? "" : "."} ${what} ${by} ${held === 1 ? "stays" : "stay"}.`;
}
