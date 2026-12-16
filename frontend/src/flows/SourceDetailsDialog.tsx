import { lazy, Suspense, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { inspectKnowledgeSource, listKnowledgeSources, updateKnowledgeSource } from "../api/knowledgeSources";
import type { LegalHold } from "../api/legalHolds";
import { LegalHoldBadge } from "../components/LegalHoldBadge";
import {
  absentHeldLine,
  accessRuleWords,
  ASSIGNED_ROWS,
  BLOCKED_LINE,
  canReadAgain,
  channelLabel,
  channelName,
  channelStatusWords,
  copiesWithheld,
  detailsHidden,
  effectiveRetentionLine,
  DOCUMENTS_IN_LIBRARY,
  evidenceWords,
  EXCLUDE,
  EXCLUDED_HEADING,
  excludeConfirm,
  excludeLabel,
  exclusionRefusal,
  EXCLUSIONS_UNREADABLE_LINE,
  exclusionsUnreadable,
  hasExclusionList,
  isAssignedSource,
  isWorkerSource,
  kindLabel,
  LAST_FULL_LISTING,
  LET_BACK_IN,
  letInConfirm,
  letInLabel,
  NO_DOCUMENT_LIMIT,
  NONE_EXCLUDED,
  participantsUnavailableLine,
  pendingChangeLine,
  PRIVACY_AND_RETENTION,
  PRIVACY_WORDS,
  turnTimesLine,
  RECORDING_LINKS_LABEL,
  retentionSummary,
  RETIREMENT_HELD,
  SHOW_ITS_DOCUMENTS,
  SIGN_IN_TO_EXCLUDE,
  slackChannelsOf,
  slackFollowLine,
  slackLimitLine,
  sourceConfigText,
  sourceItemText,
  syncBadge,
  takesControls,
  type KnowledgeSourceChannel,
  type KnowledgeSourceDetail,
  type PlaceNoun,
  type SourceCaller,
} from "../lib/knowledgeSources";
import { humanizeError } from "../lib/errorWords";
import { fmtInt, listTimeTitle } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { waitingDeletions } from "../lib/legalHolds";
import { sendExclusion, type ExclusionAction } from "../lib/sourceExclusion";
import { useStore } from "../lib/state";
import { MORE_SHOWN, useShowMore } from "../lib/useShowMore";
import { NameBadge } from "../components/AgentBadge";
import { confirmAction } from "../components/ConfirmDialog";
import { CopyButton } from "../components/CopyButton";
import { HeldCases } from "../components/SuiteHoldNotice";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, ListTime, Loading, MetaList, MetaRow, SectionHeading, Unavailable } from "../components/ui";
import { cascadeLine } from "../lib/deletedDocuments";
import { heldWords } from "../views/admin/ProposalChecksCell";
import { SlackNotice } from "./SlackNotice";

const ReadAgainDialog = lazy(() => import("./ReadAgainDialog").then((m) => ({ default: m.ReadAgainDialog })));
const SourcePrivacyDialog = lazy(() =>
  import("./SourcePrivacyDialog").then((m) => ({ default: m.SourcePrivacyDialog })),
);

/** A served source's retention, read-only: what keeps or deletes its copies, the deletions
 *  that wait, what removals did to the decisions mined from them, and who changes it. */
function PrivacySummary({
  detail,
  admin,
  onEdit,
}: {
  detail: KnowledgeSourceDetail;
  admin: boolean;
  onEdit: () => void;
}) {
  const pending = detail.pending_changes ?? [];
  const summary = retentionSummary(detail);
  const effective = effectiveRetentionLine(detail.effective_retention);
  const cascade = cascadeLine(detail.cascade);
  return (
    <section>
      <SectionHeading label={PRIVACY_WORDS.title} level={3} />
      <div className="space-y-1 text-sm">
        {detail.retention_unreadable ? <p>{BLOCKED_LINE.retention_unreadable}</p> : summary && <p>{summary}</p>}
        {effective && <p className="text-text-muted">{effective}</p>}
        {pending.map((c) => (
          <p key={c.id}>{pendingChangeLine(c)}</p>
        ))}
        {cascade && <p className="text-text-muted">{cascade}</p>}
        {admin ? (
          <Link component="button" type="button" size="sm" onClick={onEdit}>
            {PRIVACY_AND_RETENTION}
          </Link>
        ) : (
          <p className="text-text-muted">{PRIVACY_WORDS.adminOnly}</p>
        )}
      </div>
    </section>
  );
}

/** Under a Slack source's channels: what leaves Loom when Slack deletes it, and up to when
 *  Slack's deletions and edits are reflected. */
export const SLACK_DELETIONS_FOLLOWED = "Messages deleted in Slack are removed from Loom.";
export const SLACK_NOT_YET_REREAD =
  "Loom has not yet reread every channel; the time up to which deletions and edits are reflected shows here once it has.";

/** A slack source's channels, each with when reading started and what its status means,
 *  then how far Loom follows Slack's deletions and edits, and the notice. A namespace
 *  admin reads a stopped channel again, and removes a deleted one from the source. */
function SlackChannelsSection({
  detail,
  admin,
  busy,
  headingId,
  rowRef,
  onReadAgain,
  onRemove,
}: {
  detail: KnowledgeSourceDetail;
  admin: boolean;
  /** The channel whose removal is in flight; every other button waits for it. */
  busy: string | null;
  headingId: string;
  rowRef: (id: string, el: HTMLLIElement | null) => void;
  onReadAgain: (c: KnowledgeSourceChannel) => void;
  onRemove: (c: KnowledgeSourceChannel) => void;
}) {
  const channels = slackChannelsOf(detail);
  const follow = slackFollowLine(detail.sync);
  const limit = slackLimitLine(detail.sync);
  const old = detail.sync.slack_old_reply_edits_reflected_at;
  return (
    <section className="space-y-2">
      <SectionHeading label="Channels" level={3} count={channels.length} id={headingId} focusable />
      <ul className="divide-y divide-border text-sm">
        {channels.map((c) => {
          const words = channelStatusWords(c.status, channelName(c));
          return (
            <li key={c.id} ref={(el) => rowRef(c.id, el)} tabIndex={-1} className="flex items-start gap-2 py-1.5">
              <div className="min-w-0 flex-1">
                <div className="break-words">{channelLabel(c)}</div>
                {c.read_from && (
                  <div className="text-xs text-text-muted">Reading since {listTimeTitle(c.read_from)}</div>
                )}
                {words && <div className="text-xs text-text-muted break-words">{words}</div>}
              </div>
              {admin && canReadAgain(c.status) && (
                <Button
                  type="secondary"
                  htmlType="button"
                  className="shrink-0"
                  aria-label={`Read ${channelName(c)} again`}
                  disabled={busy !== null}
                  onClick={() => onReadAgain(c)}
                >
                  Read again…
                </Button>
              )}
              {admin && c.status === "channel_not_found" && (
                <BusyButton
                  type="secondary"
                  htmlType="button"
                  className="shrink-0"
                  aria-label={`Remove ${channelName(c)} from this source`}
                  busy={busy === c.id}
                  disabled={busy !== null && busy !== c.id}
                  onClick={() => onRemove(c)}
                >
                  Remove from this source
                </BusyButton>
              )}
            </li>
          );
        })}
      </ul>
      <div className="space-y-0.5 text-xs text-text-muted">
        <p>{SLACK_DELETIONS_FOLLOWED}</p>
        {follow ? (
          <p className={follow.behind ? "text-warn" : undefined}>{follow.text}</p>
        ) : (
          <p>{SLACK_NOT_YET_REREAD}</p>
        )}
        {old && <p>Edits of replies in threads quiet for more than 7 days are reflected up to {listTimeTitle(old)}.</p>}
        {limit && <p>{limit}</p>}
      </div>
      <SlackNotice
        notice={detail.notice ?? ""}
        names={channels.map((c) => c.name || c.id)}
        lead="Post this in a channel again whenever its members need it."
      />
    </section>
  );
}

const UNAVAILABLE = "Not available to you";
const WORKER = "Not shown for worker sources";
// The server withholds an owner's details too when it cannot verify their connection,
// grant or destination.
const UNVERIFIED = "Your access to this source could not be verified";
const OWNER_LIVE = "As its owner you also get live results from the provider in your own searches.";

/** A long list drawn a step at a time (`useShowMore`). The last press removes the button,
 *  and the first row it added takes the focus. */
function CutList<T>({
  items,
  keyOf,
  className,
  rowClassName,
  children,
}: {
  items: T[];
  keyOf: (item: T) => string;
  className?: string;
  rowClassName?: string;
  children: (item: T) => ReactNode;
}) {
  const more = useShowMore(items, MORE_SHOWN, {
    key: keyOf,
    rows: (ul) =>
      [...(ul?.querySelectorAll<HTMLLIElement>(":scope > li") ?? [])].map((li) => [li.dataset.key ?? "", li]),
  });
  return (
    <>
      <ul ref={more.list} className={className}>
        {more.shown.map((item) => (
          <li key={keyOf(item)} data-key={keyOf(item)} tabIndex={-1} className={rowClassName}>
            {children(item)}
          </li>
        ))}
      </ul>
      {more.moreLabel && (
        <Button type="secondary" htmlType="button" className="mt-1" onClick={more.showMore}>
          {more.moreLabel}
        </Button>
      )}
    </>
  );
}

/** A button's key among the dialog's exclusion buttons: what it does and to which address. */
function buttonKey(action: ExclusionAction, uri: string): string {
  return `${action}:${uri}`;
}

/** One document source as knowledge.source.inspect answers it: its settings, who reads
 *  its copies as the server states it, its last sync, the documents it wrote and the
 *  documents its exclusion list keeps out. A source assigned to a worker subject shows
 *  who syncs it, what it reads and where its copies are stored. Under a file a required
 *  regression suite holds, the place's administrator opens the cases of its text. Where
 *  the source keeps an exclusion list, a listed document is excluded and an excluded one
 *  let back in: each change is confirmed, sent once, and moves the row in place without a
 *  second read. */
export function SourceDetailsDialog({
  org,
  namespace,
  name,
  noun,
  caller,
  holdFacts,
  onChanged,
  onShowDocuments,
  onClose,
  focusChannels = false,
}: {
  org: string;
  namespace: string;
  name: string;
  /** Opened from a row's "Read a channel again…": the Channels heading takes the focus. */
  focusChannels?: boolean;
  /** What the copy calls the place the source lives on. */
  noun: PlaceNoun;
  /** Who looks at the source: decides which exclusion buttons carry a reason. */
  caller: SourceCaller;
  /** The list's read of the namespace's holds, for the badge's tooltip. */
  holdFacts?: ReadonlyMap<string, LegalHold>;
  /** The server took a change of the source: its exclusion list, its channels, its
   *  retention or its recording links. */
  onChanged: () => void;
  /** Lists an assigned source's documents where the dialog was opened; absent where no
   *  list of them is on the page. */
  onShowDocuments?: (source: string) => void;
  onClose: () => void;
}) {
  const [detail, setDetail] = useState<KnowledgeSourceDetail | null>(null);
  const [error, setError] = useState<unknown>(null);
  // Bumped when Privacy and retention… changed the source: the details are read again.
  const [nonce, setNonce] = useState(0);
  const [privacyOpen, setPrivacyOpen] = useState(false);
  useAbortableEffect(
    (signal, live) => {
      inspectKnowledgeSource({ org, namespace }, name, { signal })
        .then((d) => live() && setDetail(d))
        .catch((e) => live() && setError(e));
    },
    [org, namespace, name, nonce],
  );
  const expired = useStore((s) => s.sessionExpired);
  // The exclusion button whose call is in flight; every other one waits for it.
  const [pending, setPending] = useState<string | null>(null);
  // Whether the server took a change of the list since the details opened.
  const [written, setWritten] = useState(false);
  // Where the focus goes once the lists are drawn again after a change: an exclusion
  // button by its key, or the Excluded heading for null.
  const [focusTo, setFocusTo] = useState<{ key: string | null } | null>(null);
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const excludedId = useId();
  useEffect(() => {
    if (!focusTo) return;
    const button = focusTo.key ? buttons.current.get(focusTo.key) : undefined;
    (button ?? document.getElementById(excludedId))?.focus();
  }, [focusTo, excludedId]);
  // A Slack source's channels: the one Read again opened for, the one whose removal is
  // in flight, and where the focus goes once the reloaded list renders (a channel's row,
  // else the Channels heading).
  const [readAgain, setReadAgain] = useState<KnowledgeSourceChannel | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);
  const [channelFocus, setChannelFocus] = useState<{ row: string | null } | null>(focusChannels ? { row: null } : null);
  const channelsId = useId();
  const channelRows = useRef(new Map<string, HTMLLIElement>());
  const channelRow = (id: string, el: HTMLLIElement | null) => {
    if (el) channelRows.current.set(id, el);
    else channelRows.current.delete(id);
  };
  useEffect(() => {
    if (!channelFocus || !detail) return;
    const row = channelFocus.row ? channelRows.current.get(channelFocus.row) : undefined;
    const target = row ?? document.getElementById(channelsId);
    if (!target) return;
    target.focus();
    setChannelFocus(null);
  }, [channelFocus, channelsId, detail]);
  // The channels as the list answers them now: one list call, in place.
  const reloadChannels = async (focus: string | null) => {
    try {
      const listed = await listKnowledgeSources({ org, namespace });
      const fresh = listed.sources.find((src) => src.name === name);
      if (fresh) setDetail((d) => (d ? { ...d, channels: fresh.channels, items: fresh.items ?? d.items } : d));
    } catch (e) {
      setError(e);
      return;
    }
    setChannelFocus({ row: focus });
    onChanged();
  };
  const removeChannel = async (c: KnowledgeSourceChannel) => {
    if (removing) return;
    setRemoving(c.id);
    try {
      await updateKnowledgeSource({ org, namespace }, name, { remove_items: [{ type: "channel", id: c.id }] });
    } catch (e) {
      setRemoving(null);
      setError(e);
      return;
    }
    await reloadChannels(null);
    setRemoving(null);
  };
  // "Show its documents" closed the dialog: the page that lists them takes the focus.
  const toLibrary = useRef(false);
  const okTurn = detail?.sync.status === "ok";
  const navigate = useStore((s) => s.navigate);
  // Answered to a namespace admin alone: the deletions of its documents that wait on holds.
  const waiting = waitingDeletions(detail?.deferred_deletions, detail?.kind);
  // The server shows a connected source's details only to its verified owner, a source
  // worker's registration's to nobody, and an assigned source's to every reader of its
  // namespace.
  const worker = !!detail && isWorkerSource(detail);
  const assigned = !!detail && isAssignedSource(detail);
  const hidden = !!detail && !assigned && (detailsHidden(detail) || worker);
  const unavailable = worker ? WORKER : detail?.owned_by_caller ? UNVERIFIED : UNAVAILABLE;
  // A source worker's registration reads selected resources, live or from a copy.
  const rule = accessRuleWords(detail?.access_rule, noun, worker && !assigned);
  const evidence = detail ? evidenceWords(detail) : null;
  // The provider answers a connected source's owner live only when the server verified
  // them and the source is served, which is when the provider's permissions decide who
  // reads its copies.
  const ownerLive =
    !hidden && detail?.credential_mode === "connected" && detail.owned_by_caller === true && rule.token !== "";
  const copies = [rule.copy, rule.later].filter(Boolean);
  const turnTimes = detail ? turnTimesLine(detail.kind, detail.time_precision_counts) : "";
  // The files a required regression suite holds, as the server listed them to this caller;
  // a source whose copies are in a mirror, and an older server, answer none.
  const held = detail?.sync.checks_held ?? [];
  const heldTotal = detail?.sync.checks_held_total ?? 0;
  // The held files whose cases are open, by address. While one is, the list is not a
  // scroll box of its own: a table never sits in a second one.
  const [casesOpen, setCasesOpen] = useState<ReadonlySet<string>>(new Set());
  const showCases = (uri: string, open: boolean) =>
    setCasesOpen((was) => {
      const next = new Set(was);
      if (open) next.add(uri);
      else next.delete(uri);
      return next;
    });
  // A mirrored source and a source worker's registration keep no exclusion list, and an
  // older server answers none: no exclusion control is drawn for any of them.
  const exclusions = detail && hasExclusionList(detail) ? detail.exclusions : undefined;
  // The server answers an unreadable list as an empty one: it is never shown as empty. A
  // change the server took wrote the list again, so it reads from then on, whatever the
  // sync block read when the details opened says.
  const unreadable =
    !written && !!detail && !!exclusions && exclusions.length === 0 && exclusionsUnreadable(detail.sync);
  // Why this caller's exclusion buttons send nothing; null when they do.
  const reason = detail ? (exclusionRefusal(detail, caller, noun) ?? (expired ? SIGN_IN_TO_EXCLUDE : null)) : null;
  // An assigned source's copies are withheld: its badge says so, as its list row does.
  const withheld = assigned && detail ? copiesWithheld(detail.sync, detail.created_at) : "";

  const change = async (action: ExclusionAction, uri: string, title: string) => {
    if (!detail || pending) return;
    const asked = action === "exclude" ? excludeConfirm(name, title) : letInConfirm(name, title);
    if (!(await confirmAction(asked))) return;
    setPending(buttonKey(action, uri));
    const done = await sendExclusion({ org, namespace }, name, { source_uri: uri, title }, action);
    setPending(null);
    if (!done) return;
    setWritten(true);
    // The lists are changed in place, as the server changed them: the dialog reads
    // nothing again. The focus goes to the row that followed, else to the heading.
    const rows = action === "exclude" ? detail.documents : (detail.exclusions ?? []);
    const next = rows[rows.findIndex((row) => row.source_uri === uri) + 1];
    setDetail((d) => {
      if (!d) return d;
      const listed = d.exclusions ?? [];
      if (action === "let-in") return { ...d, exclusions: listed.filter((e) => e.source_uri !== uri) };
      const doc = d.documents.find((x) => x.source_uri === uri);
      // The server keeps an entry it already holds for the address.
      const entry = { source_uri: uri, document_id: doc?.document_id || uri, title: doc?.title ?? "" };
      return {
        ...d,
        documents: d.documents.filter((x) => x.source_uri !== uri),
        exclusions: listed.some((e) => e.source_uri === uri) ? listed : [...listed, entry],
      };
    });
    setFocusTo({ key: next ? buttonKey(action, next.source_uri) : null });
    onChanged();
  };
  const changeButton = (action: ExclusionAction, uri: string, title: string) => {
    const key = buttonKey(action, uri);
    return (
      <Unavailable reason={reason}>
        <BusyButton
          ref={(el) => {
            if (el) buttons.current.set(key, el);
            else buttons.current.delete(key);
          }}
          type="secondary"
          htmlType="button"
          className="shrink-0"
          aria-label={action === "exclude" ? excludeLabel(title) : letInLabel(title)}
          busy={pending === key}
          disabled={pending !== null && pending !== key}
          onClick={() => void change(action, uri, title)}
        >
          {action === "exclude" ? EXCLUDE : LET_BACK_IN}
        </BusyButton>
      </Unavailable>
    );
  };

  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={name}
      className="w-full max-w-[640px]"
      onCloseAutoFocus={(event) => {
        if (!toLibrary.current) return;
        event.preventDefault();
        onShowDocuments?.(name);
      }}
    >
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error, { read: true })} />}
      {!error && detail === null && <Loading label="Loading the source" />}
      {detail && (
        <div className="space-y-4">
          {detail.kind === "recording" && detail.participants === "unavailable" && (
            <p className="text-sm">{participantsUnavailableLine(detail.missing_scope ?? "")}</p>
          )}
          <MetaList>
            <MetaRow label="Kind">{kindLabel(detail.kind)}</MetaRow>
            {detail.kind === "recording" && detail.recording_links !== undefined && (
              <MetaRow label={RECORDING_LINKS_LABEL}>{detail.recording_links ? "On" : "Off"}</MetaRow>
            )}
            {/* How many of its transcripts place each turn in time; a mirrored source's are
                counted for nobody, so it answers none. */}
            {!!turnTimes && <MetaRow label="Turn times">{turnTimes}</MetaRow>}
            {/* Answered to a namespace admin alone: the holds that name the source, and its
                documents any hold preserves. */}
            {detail.on_hold || detail.documents_on_hold || waiting.total ? (
              <MetaRow label="Legal hold">
                {detail.on_hold && detail.hold_ids?.length ? (
                  <div>
                    <LegalHoldBadge holdIds={detail.hold_ids} namespace={namespace} facts={holdFacts} />
                  </div>
                ) : null}
                {detail.documents_on_hold ? (
                  <div>
                    {detail.documents_on_hold.toLocaleString()} of its documents{" "}
                    {detail.documents_on_hold === 1 ? "is" : "are"} preserved
                  </div>
                ) : null}
                {waiting.total ? (
                  <div>
                    {waiting.total.toLocaleString()} {waiting.total === 1 ? "deletion waits" : "deletions wait"} on
                    legal holds ({waiting.byCause}){" "}
                    <Button type="empty" htmlType="button" onClick={() => navigate("admin:legal_holds")}>
                      Legal holds
                    </Button>
                  </div>
                ) : null}
              </MetaRow>
            ) : null}
            <MetaRow label="Access">
              {[rule.policy, ...rule.limits, rule.token].filter(Boolean).map((line) => (
                <div key={line}>{line}</div>
              ))}
            </MetaRow>
            {/* Whether a current listing of the provider's permissions stands behind the
                copies: a connected source's to its owner, and that of a source no person
                owns to the place's administrators. */}
            {evidence && (
              <MetaRow label="Permissions">
                {evidence.badge && (
                  <div>
                    <Badge text={evidence.badge} state="warning" size="sm" />
                  </div>
                )}
                <div>{evidence.text}</div>
              </MetaRow>
            )}
            {/* Left out when the server answers neither fact about the copies. */}
            {copies.length > 0 && (
              <MetaRow label="Copies">
                {copies.map((line) => (
                  <div key={line}>{line}</div>
                ))}
                {ownerLive && <div>{OWNER_LIVE}</div>}
              </MetaRow>
            )}
            {/* What it reads: its items; a recording source's config, or an older
                server's, which answers no items. An assigned source: who syncs it, with
                which reader, what it reads and keeps at most, who assigned it, and the
                start of the address of each copy. Its items carry an id and no type. */}
            {assigned ? (
              <>
                <MetaRow label={ASSIGNED_ROWS.worker}>
                  <NameBadge name={detail.worker_subject ?? ""} quiet />
                </MetaRow>
                <MetaRow label={ASSIGNED_ROWS.reader}>{detail.reader}</MetaRow>
                <MetaRow label={ASSIGNED_ROWS.reads} mono>
                  <CutList
                    items={(detail.items ?? []).map((item) => String(item.id ?? ""))}
                    keyOf={(id) => id}
                    rowClassName="break-all"
                  >
                    {(id) => id}
                  </CutList>
                </MetaRow>
                <MetaRow label={ASSIGNED_ROWS.limit}>
                  {detail.max_documents ? fmtInt(detail.max_documents) : NO_DOCUMENT_LIMIT}
                </MetaRow>
                <MetaRow label={ASSIGNED_ROWS.manager}>
                  <NameBadge name={detail.managed_by ?? ""} quiet />
                </MetaRow>
                {!!detail.uri_prefix && (
                  <MetaRow label={ASSIGNED_ROWS.prefix} mono className="break-all">
                    {detail.uri_prefix}
                  </MetaRow>
                )}
              </>
            ) : hidden ? (
              <MetaRow label="Reads">{unavailable}</MetaRow>
            ) : detail.kind === "slack" ? (
              // Its channels are a section of their own, below; the row says what each reads.
              <MetaRow label="Earlier threads">
                {detail.backfill_days
                  ? `Threads started up to ${detail.backfill_days} ${detail.backfill_days === 1 ? "day" : "days"} before each channel was added`
                  : "None: only messages posted after each channel was added"}
              </MetaRow>
            ) : detail.items?.length ? (
              <MetaRow label="Reads" mono>
                {detail.items.map((item) => (
                  <div key={sourceItemText(item)}>{sourceItemText(item)}</div>
                ))}
              </MetaRow>
            ) : (
              Object.entries(detail.config).map(([k, v]) => (
                <MetaRow key={k} label={k} mono>
                  {sourceConfigText(v)}
                </MetaRow>
              ))
            )}
            {!!detail.include?.length && <MetaRow label="File kinds">{detail.include.join(", ")}</MetaRow>}
            {/* The person whose account reads the source, and who alone reconnects it:
                answered to them and to the place's administrators. */}
            {!!detail.owner_subject && (
              <MetaRow label="Connected by">
                <NameBadge name={detail.owner_subject} quiet />
              </MetaRow>
            )}
            {!assigned && <MetaRow label="Added by">{hidden ? unavailable : detail.created_by || "—"}</MetaRow>}
            <MetaRow label="Last sync">
              {hidden && unavailable}
              {!hidden && detail.sync.last_synced_at && (
                <>
                  <ListTime time={detail.sync.last_synced_at} />
                  {" · "}
                </>
              )}
              {!hidden && syncBadge(detail.sync, detail.credential_mode, detail.max_documents, withheld).text}
            </MetaRow>
            {/* An assigned source's sync block is answered to every reader of the namespace,
                so the row does not follow `hidden`. */}
            {(detail.sync.absent_held ?? 0) > 0 && (
              <MetaRow label={RETIREMENT_HELD} tone="warn">
                <div>{absentHeldLine(detail.sync)}</div>
                {detail.sync.last_full_at && (
                  <div>
                    {LAST_FULL_LISTING} <ListTime time={detail.sync.last_full_at} />
                  </div>
                )}
              </MetaRow>
            )}
            {/* A failed turn's error, or why an ok turn stopped early. */}
            {detail.sync.error && (
              <MetaRow label={okTurn ? "Note" : "Error"} tone={okTurn ? undefined : "danger"}>
                {detail.sync.error}
              </MetaRow>
            )}
          </MetaList>
          {takesControls(detail) ? (
            <PrivacySummary detail={detail} admin={caller.admin} onEdit={() => setPrivacyOpen(true)} />
          ) : (
            cascadeLine(detail.cascade) && <p className="text-sm text-text-muted">{cascadeLine(detail.cascade)}</p>
          )}
          {detail.kind === "slack" && !hidden && (
            <SlackChannelsSection
              detail={detail}
              admin={caller.admin && !expired}
              busy={removing}
              headingId={channelsId}
              rowRef={channelRow}
              onReadAgain={setReadAgain}
              onRemove={(c) => void removeChannel(c)}
            />
          )}
          {heldTotal > 0 && (
            <section>
              <SectionHeading label="Held by a required regression suite" level={3} count={heldTotal} />
              <p className="text-sm text-text-muted">
                These files changed at the source and wait for passing results. The stored revision of each stays
                served.
              </p>
              <ul className={`mt-1 divide-y divide-border ${casesOpen.size === 0 ? "max-h-64 overflow-y-auto" : ""}`}>
                {held.map((h) => {
                  const words = heldWords(h);
                  return (
                    <li key={h.source_uri} className="space-y-1 py-1.5 text-xs">
                      <div className="break-all font-mono">{h.source_uri}</div>
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                        <span>
                          Suite <span className="break-all font-mono">{h.suite}</span>, revision {fmtInt(h.revision)}
                        </span>
                        {words && <Badge text={words.text} state={words.state} size="sm" ellipsisContent={false} />}
                      </div>
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                        <span className="break-all font-mono">{h.content_sha256}</span>
                        <CopyButton
                          text={h.content_sha256}
                          label="Copy hash"
                          ariaLabel={`Copy hash of ${h.source_uri}`}
                          className="shrink-0"
                        />
                      </div>
                      {/* The read is the administrator's: the server refuses any other role. */}
                      {caller.admin && h.content_sha256 && (
                        <HeldCases
                          scope={{ org, namespace }}
                          target={{ sourceUri: h.source_uri }}
                          contentSha256={h.content_sha256}
                          of={h.source_uri}
                          onOpenChange={(open) => showCases(h.source_uri, open)}
                        />
                      )}
                    </li>
                  );
                })}
              </ul>
              {heldTotal > held.length && (
                <p className="mt-1 text-xs text-text-muted">and {fmtInt(heldTotal - held.length)} more</p>
              )}
              <p className="mt-1 text-xs text-text-muted">
                An administrator of the namespace records passing results for a hash from a runner, under the document's
                address; the next sync writes the file.
              </p>
            </section>
          )}
          <section>
            <SectionHeading
              label="Documents"
              level={3}
              count={hidden || assigned ? undefined : detail.documents.length}
            />
            {assigned && onShowDocuments ? (
              // The server lists an assigned source's documents in no answer of its
              // details: the page that opened the dialog lists them.
              <>
                <p className="text-sm text-text-muted">{DOCUMENTS_IN_LIBRARY}</p>
                <Button
                  type="secondary"
                  htmlType="button"
                  className="mt-1"
                  onClick={() => {
                    toLibrary.current = true;
                    onClose();
                  }}
                >
                  {SHOW_ITS_DOCUMENTS}
                </Button>
              </>
            ) : hidden || assigned ? (
              <p className="text-sm text-text-muted">
                {worker
                  ? "A worker source's documents are not shown."
                  : detail.owned_by_caller
                    ? `${UNVERIFIED}.`
                    : "The documents are not available to you."}
              </p>
            ) : detail.documents.length === 0 ? (
              <p className="text-sm text-text-muted">No document yet.</p>
            ) : (
              <ul className="mt-1 max-h-64 overflow-y-auto divide-y divide-border">
                {detail.documents.map((d) => (
                  <li key={d.source_uri} className="flex items-center gap-2 py-1.5 text-xs">
                    <span className="min-w-0 flex-1 truncate">{d.title || d.source_uri}</span>
                    <ListTime time={d.ingested_at} quiet />
                    {exclusions && changeButton("exclude", d.source_uri, d.title || d.source_uri)}
                  </li>
                ))}
              </ul>
            )}
          </section>
          {exclusions && (
            <section>
              <SectionHeading
                label={EXCLUDED_HEADING}
                level={3}
                count={unreadable ? undefined : exclusions.length}
                id={excludedId}
                focusable
              />
              {unreadable ? (
                <p className="text-sm text-text-muted">{EXCLUSIONS_UNREADABLE_LINE}</p>
              ) : exclusions.length === 0 ? (
                <p className="text-sm text-text-muted">{NONE_EXCLUDED}</p>
              ) : (
                <CutList
                  items={exclusions}
                  keyOf={(e) => e.source_uri}
                  className="mt-1 max-h-64 overflow-y-auto divide-y divide-border"
                  rowClassName="flex items-center gap-2 py-1.5 text-xs"
                >
                  {(e) => (
                    <>
                      <span className="min-w-0 flex-1">
                        <span className="block break-words">{e.title || e.document_id}</span>
                        {e.title && <span className="block break-all font-mono text-text-muted">{e.document_id}</span>}
                      </span>
                      {changeButton("let-in", e.source_uri, e.title || e.document_id)}
                    </>
                  )}
                </CutList>
              )}
            </section>
          )}
        </div>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
      {privacyOpen && detail && (
        <Suspense fallback={null}>
          <SourcePrivacyDialog
            org={org}
            namespace={namespace}
            source={detail}
            layer="confirm"
            onChanged={() => {
              setNonce((n) => n + 1);
              onChanged();
            }}
            onClose={() => setPrivacyOpen(false)}
          />
        </Suspense>
      )}
      {readAgain && detail && (
        <Suspense fallback={null}>
          <ReadAgainDialog
            org={org}
            namespace={namespace}
            source={name}
            channel={readAgain}
            backfillDays={detail.backfill_days ?? 0}
            onDone={() => void reloadChannels(readAgain.id)}
            onClose={() => setReadAgain(null)}
          />
        </Suspense>
      )}
    </Modal>
  );
}
