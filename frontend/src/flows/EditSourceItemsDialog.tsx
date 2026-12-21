import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
  type KnowledgeSourceParsedLink,
  type KnowledgeSourceUpdateChanges,
  type KnowledgeSourceUpdateResult,
} from "../api/knowledgeSources";
import { docsText } from "../lib/docsText";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import {
  actorScope,
  authorTagsBody,
  authorTagsChoice,
  BACKFILL_PROBLEM,
  backfillDaysValid,
  CHANNEL_SHORT,
  commentsChoice,
  followItem,
  followPatternProblems,
  channelLabel,
  channelName,
  detailsHidden,
  hasMiningSwitch,
  MAX_BACKFILL_DAYS,
  MINE_DECISIONS_HELP,
  MINE_DECISIONS_LABEL,
  okChannelNames,
  slackChannelsOf,
  slackRefusalLines,
  SOURCE_FIELD_LABELS,
  sourceItemText,
  sourceLinkProblems,
  sourceLinks,
  storedFollowItem,
  type KnowledgeSource,
  type KnowledgeSourceChannel,
} from "../lib/knowledgeSources";
import { notApplied, notAppliedLine } from "../lib/notApplied";
import { NoticeChanged, SlackAttestation, SlackRefusal } from "./SlackNotice";
import { useStore } from "../lib/state";
import { Alert } from "../components/ui/Alert";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";
import { FollowPatterns } from "./FollowPatterns";
import { FOLLOW_CHANNELS_LABEL, FOLLOW_NOTHING_READ } from "./SourceRegistrationFields";
import { SourceAuthorTags } from "./SourceAuthorTags";
import { SourceComments } from "./SourceComments";
import { SourceLinkPreview, validateSourceLinkPreview } from "./SourceLinkPreview";

interface Props {
  org: string;
  namespace: string;
  source: KnowledgeSource;
  canManage: boolean;
  onClose: () => void;
  onUpdated: () => void;
  onCloseAutoFocus?: (event: Event) => void;
}

/** A definite refusal: the server answered that it wrote nothing. A lost answer, a timeout,
 *  a conflict or a server error leaves the outcome unknown. */
function refused(e: unknown): boolean {
  return e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 409;
}

/** A slack update's check answered with the notice: the channels it adds are readable, or
 *  it widens the backfill window. */
function noticeAsked(e: unknown): e is ApiError {
  return e instanceof ApiError && e.code === "BAD_CONFIG" && e.detail.reason === "members_not_notified";
}

/** A link to a channel the source holds adds nothing, and the update's check would answer
 *  the notice for no channel: the person removes it before the check. */
function heldLinkProblems(parsed: KnowledgeSourceParsedLink[], channels: KnowledgeSourceChannel[]): string[] {
  const held = new Map(channels.map((c) => [c.id, c]));
  return parsed.flatMap((row) => {
    const c = held.get(String(row.item.id ?? ""));
    return c ? [`${row.link}: ${channelName(c)} is already a channel of this source; remove this link.`] : [];
  });
}

/** The line of a save an older server answered without `missed`. One that `stored` the
 *  rest says so, and offers a retry only for a field the form still holds: the members'
 *  statement left with the links it was given for, and no control gives it alone. */
function unappliedLine(missed: string[], stored: boolean): string {
  if (!stored) return notAppliedLine(missed, { labels: SOURCE_FIELD_LABELS });
  const then = missed.some((f) => f !== "members_notified") ? docsText("ui.not_applied.then") : "";
  return notAppliedLine(missed, { stored: "Saved", labels: SOURCE_FIELD_LABELS, then });
}

export function EditSourceItemsDialog(props: Props) {
  const scope = useStore(actorScope);
  return (
    <EditSourceItems
      key={JSON.stringify([scope, props.org, props.namespace, props.source, props.canManage])}
      {...props}
    />
  );
}

function EditSourceItems({ org, namespace, source, canManage, onClose, onUpdated, onCloseAutoFocus }: Props) {
  const mounted = useMounted();
  const whoami = useStore((s) => s.whoami);
  // An ended session keeps the dialog and its input; changes wait for sign-in.
  const expired = useStore((s) => s.sessionExpired);
  const actor = actorScope(useStore.getState());
  const current = () => mounted.current && actor === actorScope(useStore.getState());
  const permitted =
    canManage &&
    (source.credential_mode !== "connected" ||
      (whoami?.org === org && !!whoami?.subject && source.owned_by_caller === true && !detailsHidden(source)));
  const allowed = permitted && !expired;
  const running = useRef(false);
  const linksField = useRef<HTMLDivElement>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const [linksText, setLinksText] = useState("");
  const [items, setItems] = useState(source.items ?? []);
  // A slack source's rows are its channels, with their names and statuses.
  const slack = source.kind === "slack";
  const [channels, setChannels] = useState(() => slackChannelsOf(source));
  const [removed, setRemoved] = useState<number[]>([]);
  // The switch as the server holds it, and as the form has it; null: the source has none.
  const [storedMining, setStoredMining] = useState(hasMiningSwitch(source) ? source.mine_decisions === true : null);
  const [mining, setMining] = useState(storedMining);
  const miningChanged = mining !== storedMining;
  // A slack source's follow item as the server holds it (null: none), and the switch and
  // its patterns as the form has them. A changed item replaces the stored one in
  // `add_items`; the switch turned off removes it.
  const [storedFollow, setStoredFollow] = useState(() => (slack ? storedFollowItem(source.items) : null));
  const [following, setFollowing] = useState(storedFollow !== null);
  const [includeText, setIncludeText] = useState((storedFollow?.include ?? []).join("\n"));
  const [excludeText, setExcludeText] = useState((storedFollow?.exclude ?? []).join("\n"));
  const followSent = following ? followItem(includeText, excludeText) : null;
  const followChanged =
    slack &&
    (following !== (storedFollow !== null) ||
      (following &&
        (JSON.stringify(followSent?.include) !== JSON.stringify(storedFollow?.include ?? []) ||
          JSON.stringify(followSent?.exclude) !== JSON.stringify(storedFollow?.exclude ?? []))));
  // The author tags likewise; null: the source takes no kind options.
  const [storedTags, setStoredTags] = useState(source.kind_options ? authorTagsChoice(source.kind_options) : null);
  const [tags, setTags] = useState(storedTags);
  const tagsChanged = tags !== storedTags;
  // A shared Drive source's comments likewise; null: the source has no checkbox.
  const [storedComments, setStoredComments] = useState(commentsChoice(source));
  const [comments, setComments] = useState(storedComments);
  const commentsChanged = comments !== storedComments;
  // A slack source's backfill window as the server holds it, and as the form has it; null:
  // the source answered none.
  const [storedDays, setStoredDays] = useState(slack ? (source.backfill_days ?? null) : null);
  const [daysText, setDaysText] = useState(storedDays === null ? "" : String(storedDays));
  const daysValid = backfillDaysValid(daysText);
  const days = daysValid ? Number(daysText.trim()) : null;
  const daysChanged = storedDays !== null && days !== null && days !== storedDays;
  // A wider window reads further back in every channel: its notice changes.
  const widens = daysChanged && days > storedDays;
  // Both options travel in one `kind_options`, each only when changed.
  const options = {
    ...(tagsChanged && tags !== null ? authorTagsBody(tags).kind_options : {}),
    ...(commentsChanged && comments !== null ? { include_comments: comments } : {}),
  };
  const switched = {
    ...(miningChanged && mining !== null ? { mine_decisions: mining } : {}),
    ...(Object.keys(options).length ? { kind_options: options } : {}),
    ...(daysChanged ? { backfill_days: days } : {}),
  };
  const switchedWords = [
    followChanged && (following ? "channels followed by name" : "channels no longer followed by name"),
    miningChanged && `decision mining turned ${mining ? "on" : "off"}`,
    daysChanged && `threads read back ${fmtInt(days)} ${days === 1 ? "day" : "days"}`,
    tagsChanged && `author tags turned ${tags}`,
    commentsChanged && `comments turned ${comments ? "on" : "off"}`,
  ];
  const [review, setReview] = useState<{ stamp: string; links: KnowledgeSourceParsedLink[]; valid: boolean } | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);
  // A save an older server answered without a field it sent (that field stays as edited),
  // or a check the server saved.
  const [saveNote, setSaveNote] = useState<string | null>(null);
  // A refused slack check or save, one line per channel or reason.
  const [refusal, setRefusal] = useState<string[] | null>(null);
  // A slack update's check that answered the notice for the channels it adds, and the
  // changes it was answered for; the statement holds for those changes only.
  const [asked, setAsked] = useState<{ stamp: string; notice: string; names: string[] } | null>(null);
  const [ticked, setTicked] = useState<string | null>(null);
  const [busy, setBusy] = useState<"preview" | "save" | "reload" | null>(null);
  const [needsReload, setNeedsReload] = useState(false);
  // A slack source's notice the mining switch rewrote, to post again; Done closes.
  const [changedNotice, setChangedNotice] = useState("");
  const links = sourceLinks(linksText);
  const stamp = JSON.stringify([links, removed, mining, tags, comments, days, followSent]);
  const rows = slack ? channels.length : items.length;
  const selected = items.filter((_, index) => !slack && removed.includes(index));
  const selectedChannels = channels.filter((_, index) => slack && removed.includes(index));
  const removals = slack ? selectedChannels.length : selected.length;
  const changed =
    links.length > 0 || removals > 0 || miningChanged || tagsChanged || commentsChanged || daysChanged || followChanged;
  // A slack source's added channels and a wider window need the check's notice and the
  // person's statement; a removal, a narrower window or a switch alone needs neither.
  const needsNotice = slack && (links.length > 0 || widens);
  const noticed = needsNotice && asked?.stamp === stamp;
  const attested = noticed && ticked === stamp;
  const reviewed = slack
    ? !needsReload && changed && (!needsNotice || (review?.stamp === stamp && review.valid && attested))
    : !needsReload && review?.stamp === stamp && review.valid;
  // The server decides the source's total, counting a link to an item it holds once; its
  // refusal of a total over the cap keeps the review.
  const problems = sourceLinkProblems(source.kind, links);
  // The server refuses removing every item: a source with none is retired instead. A slack
  // source's follow item is no row, and it stays unless the switch is turned off.
  if ((rows > 0 || storedFollow !== null) && removals === rows && links.length === 0 && !following)
    problems.push("A source keeps at least one item: retire the source to remove them all.");
  if (following) problems.push(...followPatternProblems(includeText, excludeText));
  if (storedDays !== null && !daysValid) problems.push(BACKFILL_PROBLEM);

  const run = async (save: boolean) => {
    if (!current() || !allowed || needsReload || running.current || !changed || problems.length || (save && !reviewed))
      return;
    running.current = true;
    setBusy(save ? "save" : "preview");
    setError(null);
    setSaveNote(null);
    setRefusal(null);
    try {
      if (!save) {
        const controller = new AbortController();
        request.current = controller;
        const parsed = links.length
          ? (await parseKnowledgeSourceLinks({ org, namespace }, links, { signal: controller.signal })).links
          : [];
        if (!current()) return;
        const { matches, problems: failures } = validateSourceLinkPreview(parsed, source.kind, links);
        if (slack && matches) failures.push(...heldLinkProblems(parsed, channels));
        setReview(matches ? { stamp, links: parsed, valid: failures.length === 0 } : null);
        if (failures.length) {
          setError(failures.join(" "));
        } else if (matches && needsNotice && (links.length > 0 || !(await windowMoved(controller.signal)))) {
          await checkChannels(controller.signal);
        }
      } else {
        // A channel is removed by its id alone: its `read_from` is the server's.
        const removeItems = [
          ...selected,
          ...selectedChannels.map((c) => ({ type: "channel", id: c.id })),
          ...(followChanged && !following ? [{ type: "follow" }] : []),
        ];
        const body: KnowledgeSourceUpdateChanges = {
          ...(links.length ? { add_links: links } : {}),
          ...(followChanged && followSent ? { add_items: [followSent] } : {}),
          ...(removeItems.length ? { remove_items: removeItems } : {}),
          ...switched,
          ...(needsNotice ? { members_notified: true } : {}),
        };
        const sent = Object.keys(body);
        const out = await updateKnowledgeSource({ org, namespace }, source.name, body);
        if (!current()) return;
        const missed = notApplied(out, sent);
        if (missed.length) {
          // An older build served the call without these fields and stored the rest. No
          // success is said: the page reads the source again when the dialog closes.
          const stored = missed.length < sent.length;
          if (stored) takeStored(out, missed);
          setSaveNote(unappliedLine(missed, stored));
          return;
        }
        onUpdated();
        // The notice says whether a language model reads the channels: a switch alone
        // rewrote it after the members were told (added channels showed it before).
        const notice = out.notice ?? "";
        if (slack && !links.length && miningChanged && notice && notice !== (source.notice ?? "")) {
          setChangedNotice(notice);
          return;
        }
        onClose();
      }
    } catch (e) {
      if (!current()) return;
      const lines = slack ? slackRefusalLines(e) : null;
      if (save && refused(e)) {
        // A refusal wrote nothing: the review stands and the error says what to change.
        if (lines) setRefusal(lines);
        else setError(humanizeError(e));
      } else if (!save && lines) {
        setReview(null);
        setRefusal(lines);
      } else {
        setReview(null);
        if (save) setNeedsReload(true);
        setError(humanizeError(e));
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(null);
    }
  };

  /** What an update stored, taken into the form: the items as the answer holds them, and
   *  the stored edits leave it. A field an older server `missed` stays as edited, so Save
   *  sends only those again, while the members' statement leaves with the links it was
   *  given for and the removals with the rows they picked. The channels in `unsent`, which
   *  the call did not name for removal, stay selected where the answer still holds them. */
  const takeStored = (out: KnowledgeSourceUpdateResult, missed: string[], unsent: string[] = []) => {
    const fresh = slackChannelsOf(out);
    setItems(out.items);
    setChannels(fresh);
    setRemoved(fresh.flatMap((c, index) => (unsent.includes(c.id) ? [index] : [])));
    if (!missed.includes("add_links")) setLinksText("");
    if (!missed.includes("mine_decisions")) setStoredMining(mining);
    if (!missed.includes("kind_options")) {
      setStoredTags(tags);
      setStoredComments(comments);
    }
    if (!missed.includes("backfill_days")) setStoredDays(days ?? storedDays);
    if (!missed.includes("add_items") && !missed.includes("remove_items")) setStoredFollow(storedFollowItem(out.items));
    setReview(null);
  };

  /** Whether the window the server holds moved since the form read it, read again before
   *  a check of a wider window alone: a check that no longer widens the stored window needs
   *  no notice, so the server would save it, undoing the other change. A moved window
   *  becomes the stored one and the form says so, for the person to review the change
   *  again; a source the list no longer holds is left to the check to refuse. */
  const windowMoved = async (signal: AbortSignal) => {
    const result = await listKnowledgeSources({ org, namespace }, { signal });
    if (!current()) return true;
    const held = result.sources.find((entry) => entry.name === source.name)?.backfill_days;
    if (held == null || held === storedDays) return false;
    setStoredDays(held);
    setReview(null);
    setSaveNote(
      `This source now reads back ${fmtInt(held)} ${held === 1 ? "day" : "days"}: another change set it since this dialog opened. Review your change again.`,
    );
    return true;
  };

  /** The update's check of the channels a slack source adds or of a wider window: an update
   *  naming channels to add or widening the window without the statement writes nothing,
   *  and answers the notice once every added channel is readable, with the channels to post
   *  it in. The switches and the window go with the links, so the notice says whether a
   *  language model reads the channels after the save and how far back; removals are left
   *  out, as the notice does not depend on them. A window another change moved between
   *  `windowMoved` and the check may no longer widen: the server saves that check, and the
   *  form says what it saved and keeps the removals, which it did not send. */
  const checkChannels = async (signal: AbortSignal) => {
    const body = { ...(links.length ? { add_links: links } : {}), ...switched };
    let out: KnowledgeSourceUpdateResult;
    try {
      out = await updateKnowledgeSource({ org, namespace }, source.name, body, { signal });
    } catch (e) {
      if (!current()) return;
      if (!noticeAsked(e)) throw e;
      const named = Array.isArray(e.detail.channels) ? e.detail.channels : [];
      setAsked({
        stamp,
        notice: typeof e.detail.notice === "string" ? e.detail.notice : "",
        names: named.map((c) => channelName((c ?? {}) as { id: string; name: string })),
      });
      return;
    }
    if (!current()) return;
    const sent = Object.keys(body);
    const missed = notApplied(out, sent);
    const stored = missed.length < sent.length;
    if (stored) {
      // The check sent no removal: the channels picked stay picked for Save.
      const unsent = selectedChannels.map((c) => c.id);
      takeStored(out, missed, unsent);
      onUpdated();
    }
    const unsaved = removals > 0 ? " The selected channels were not removed: Save removes them." : "";
    setSaveNote(
      (missed.length
        ? unappliedLine(missed, stored)
        : `Saved: ${switchedWords.filter(Boolean).join(" · ")}. The source changed since this dialog opened, so this needed no notice.`) +
        unsaved,
    );
  };

  const reloadItems = async () => {
    if (!current() || running.current) return;
    running.current = true;
    setBusy("reload");
    setError(null);
    const controller = new AbortController();
    request.current = controller;
    try {
      const result = await listKnowledgeSources({ org, namespace }, { signal: controller.signal });
      if (!current()) return;
      const fresh = result.sources.find((entry) => entry.name === source.name);
      if (
        !fresh ||
        fresh.kind !== source.kind ||
        fresh.credential_mode !== source.credential_mode ||
        (fresh.credential_mode === "connected" && (fresh.owned_by_caller !== true || detailsHidden(fresh)))
      ) {
        setError("This source is no longer available to edit. Close this dialog and refresh sources.");
        return;
      }
      setItems(fresh.items ?? []);
      setChannels(slackChannelsOf(fresh));
      setRemoved([]);
      const freshMining = hasMiningSwitch(fresh) ? fresh.mine_decisions === true : null;
      setStoredMining(freshMining);
      setMining(freshMining);
      const freshTags = fresh.kind_options ? authorTagsChoice(fresh.kind_options) : null;
      setStoredTags(freshTags);
      setTags(freshTags);
      const freshComments = commentsChoice(fresh);
      setStoredComments(freshComments);
      setComments(freshComments);
      const freshDays = slack ? (fresh.backfill_days ?? null) : null;
      setStoredDays(freshDays);
      setDaysText(freshDays === null ? "" : String(freshDays));
      const freshFollow = slack ? storedFollowItem(fresh.items) : null;
      setStoredFollow(freshFollow);
      setFollowing(freshFollow !== null);
      setIncludeText((freshFollow?.include ?? []).join("\n"));
      setExcludeText((freshFollow?.exclude ?? []).join("\n"));
      setReview(null);
      setNeedsReload(false);
      // The reload button goes with its note; focus moves to the field that comes next.
      requestAnimationFrame(() => linksField.current?.querySelector("textarea")?.focus());
    } catch (e) {
      if (current()) setError(humanizeError(e, { read: true }));
    } finally {
      running.current = false;
      if (mounted.current) setBusy(null);
    }
  };

  if (changedNotice)
    return (
      <DialogFrame
        open
        onCloseAutoFocus={onCloseAutoFocus}
        onOpenChange={(open) => {
          if (!open) onClose();
        }}
        title={`Edit items · ${source.name}`}
      >
        <NoticeChanged notice={changedNotice} names={okChannelNames(source.channels)} onDone={onClose} />
      </DialogFrame>
    );
  return (
    <DialogFrame
      open
      onCloseAutoFocus={onCloseAutoFocus}
      onOpenChange={(open) => {
        if (!open && busy !== "save") onClose();
      }}
      title={`Edit items · ${source.name}`}
      description={
        slack
          ? mining === null
            ? "Add channel links, remove selected channels, follow channels by name, or change how far back this source reads."
            : "Add channel links, remove selected channels, follow channels by name, change how far back this source reads, or turn decision mining on or off."
          : mining === null
            ? "Add content links or remove selected items from this source."
            : "Add content links, remove selected items, or turn decision mining on or off for this source."
      }
      footer={
        <>
          <CancelButton disabled={busy === "save"} />
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "preview"}
            disabled={
              busy !== null || needsReload || !allowed || !changed || problems.length > 0 || (slack && !needsNotice)
            }
            onClick={() => void run(false)}
          >
            Review changes
          </Button>
          <Button
            type="primary"
            htmlType="button"
            loading={busy === "save"}
            disabled={busy !== null || !allowed || !reviewed || problems.length > 0}
            onClick={() => void run(true)}
          >
            Save changes
          </Button>
        </>
      }
    >
      <p className="text-xs text-text-muted">
        These changes apply to the source's current items without replacing its other selections, account or access
        mode. Removing an item stops future imports from it. Documents held by another item or source remain.
      </p>
      {expired ? (
        <ErrorNote>Your session ended: sign in again to review or save these changes. They stay here.</ErrorNote>
      ) : (
        !permitted && (
          <ErrorNote>You no longer have access to edit this source. Close it and refresh sources.</ErrorNote>
        )
      )}
      {needsReload && (
        <>
          <ErrorNote>
            Save could not be confirmed. Reload current items before trying again, then select removals and review any
            links you still want to add.
          </ErrorNote>
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "reload"}
            disabled={busy !== null || !allowed}
            onClick={() => void reloadItems()}
          >
            Reload current items
          </Button>
        </>
      )}
      <fieldset disabled={busy !== null || !allowed || needsReload} className="space-y-4" aria-label="Item changes">
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">
            {slack ? "Select channels to remove" : "Select items to remove"}
          </legend>
          {slack && channels.length ? (
            channels.map((c, index) => (
              <Checkbox
                key={c.id}
                label={`${channelLabel(c)}${c.status === "ok" ? "" : `: ${CHANNEL_SHORT[c.status] ?? c.status}`}`}
                checked={removed.includes(index)}
                onCheckedChange={() =>
                  setRemoved((values) =>
                    values.includes(index) ? values.filter((value) => value !== index) : [...values, index],
                  )
                }
              />
            ))
          ) : !slack && items.length ? (
            items.map((item, index) => (
              <Checkbox
                key={JSON.stringify(item)}
                label={sourceItemText(item)}
                checked={removed.includes(index)}
                onCheckedChange={() =>
                  setRemoved((values) =>
                    values.includes(index) ? values.filter((value) => value !== index) : [...values, index],
                  )
                }
              />
            ))
          ) : (
            <p className="text-xs text-text-muted">Current items are not available. You can still add links.</p>
          )}
        </fieldset>
        <div ref={linksField}>
          <TextAreaField
            id="source-added-links"
            label={slack ? "Channel links to add, one per line" : "Content links to add (one per line)"}
            rows={4}
            value={linksText}
            onChange={setLinksText}
            autoFocus
          />
        </div>
        {slack && (
          <div className="space-y-2">
            <div>
              <Switch
                label={FOLLOW_CHANNELS_LABEL}
                checked={following}
                onCheckedChange={(on) => setFollowing(on === true)}
                aria-describedby="source-follow-note"
              />
              <p id="source-follow-note" className="mt-1 text-xs text-text-muted">
                {FOLLOW_NOTHING_READ}
              </p>
            </div>
            {following && (
              <FollowPatterns
                idPrefix="source"
                include={includeText}
                exclude={excludeText}
                onInclude={setIncludeText}
                onExclude={setExcludeText}
              />
            )}
          </div>
        )}
        {storedDays !== null && (
          <div>
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span>Read threads started up to</span>
              <div className="w-24">
                <NumberField
                  value={daysText}
                  onChange={(v: string) => setDaysText(v)}
                  min={0}
                  max={MAX_BACKFILL_DAYS}
                  aria-label="Days of earlier threads to read, 0 to 3,650"
                  aria-describedby="source-backfill-help"
                />
              </div>
              <span>days before each channel was added</span>
            </div>
            <p id="source-backfill-help" className="mt-1 text-xs text-text-muted">
              A wider window needs the notice posted again and is read over the next passes; a narrower one removes
              nothing already read.
            </p>
          </div>
        )}
        {mining !== null && (
          <div>
            <Switch
              label={MINE_DECISIONS_LABEL}
              checked={mining}
              onCheckedChange={(on) => setMining(on === true)}
              aria-describedby="source-mining-help"
            />
            <p id="source-mining-help" className="mt-1 text-xs text-text-muted">
              {MINE_DECISIONS_HELP}
            </p>
          </div>
        )}
        {tags !== null && storedTags !== null && (
          <SourceAuthorTags value={tags} onChange={setTags} stored={storedTags} id="source-author-tags" />
        )}
        {comments !== null && <SourceComments checked={comments} onChange={setComments} id="source-comments" />}
      </fieldset>
      {problems.length > 0 && <ErrorNote>{problems.join(" ")}</ErrorNote>}
      {review?.stamp === stamp && (
        <>
          {review.links.length > 0 && <SourceLinkPreview links={review.links} expectedKind={source.kind} />}
          {reviewed && (
            <p role="status" className="text-sm">
              {[
                links.length > 0 && `${links.length} ${links.length === 1 ? "link" : "links"} to add`,
                removals > 0 &&
                  `${removals} ${slack ? (removals === 1 ? "channel" : "channels") : removals === 1 ? "item" : "items"} to remove`,
                ...switchedWords,
              ]
                .filter(Boolean)
                .join(" · ")}
              .{links.length > 0 && " Link format reviewed."} These changes have not been saved.
            </p>
          )}
        </>
      )}
      {noticed && asked && (
        <SlackAttestation
          notice={asked.notice}
          names={asked.names}
          days={days ?? storedDays ?? 0}
          checked={attested}
          onChange={(v) => setTicked(v ? stamp : null)}
          disabled={busy !== null}
        />
      )}
      {refusal && <SlackRefusal lines={refusal} />}
      {saveNote && <Alert role="status" state="warning" text={saveNote} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
