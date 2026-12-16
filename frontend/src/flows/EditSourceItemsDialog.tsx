import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
  type KnowledgeSourceParsedLink,
} from "../api/knowledgeSources";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import {
  actorScope,
  CHANNEL_SHORT,
  channelLabel,
  channelName,
  detailsHidden,
  hasMiningSwitch,
  MEMBERS_NOTIFIED_NOT_APPLIED,
  MINE_DECISIONS_HELP,
  MINE_DECISIONS_LABEL,
  slackChannelsOf,
  slackRefusalLines,
  sourceItemText,
  sourceLinkProblems,
  sourceLinks,
  type KnowledgeSource,
  type KnowledgeSourceChannel,
} from "../lib/knowledgeSources";
import { notApplied } from "../lib/notApplied";
import { SlackAttestation, SlackRefusal } from "./SlackNotice";
import { useStore } from "../lib/state";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";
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

/** A slack update's check answered with the notice: the channels it adds are readable. */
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
  const switched = miningChanged && mining !== null ? { mine_decisions: mining } : {};
  const [review, setReview] = useState<{ stamp: string; links: KnowledgeSourceParsedLink[]; valid: boolean } | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);
  // A refused slack check or save, one line per channel or reason.
  const [refusal, setRefusal] = useState<string[] | null>(null);
  // A slack update's check that answered the notice for the channels it adds, and the
  // changes it was answered for; the statement holds for those changes only.
  const [asked, setAsked] = useState<{ stamp: string; notice: string; names: string[] } | null>(null);
  const [ticked, setTicked] = useState<string | null>(null);
  const [busy, setBusy] = useState<"preview" | "save" | "reload" | null>(null);
  const [needsReload, setNeedsReload] = useState(false);
  const links = sourceLinks(linksText);
  const stamp = JSON.stringify([links, removed, mining]);
  const rows = slack ? channels.length : items.length;
  const selected = items.filter((_, index) => !slack && removed.includes(index));
  const selectedChannels = channels.filter((_, index) => slack && removed.includes(index));
  const removals = slack ? selectedChannels.length : selected.length;
  const changed = links.length > 0 || removals > 0 || miningChanged;
  // A slack source's added channels need the check's notice and the person's statement;
  // a removal or a switch alone needs neither.
  const noticed = slack && links.length > 0 && asked?.stamp === stamp;
  const attested = noticed && ticked === stamp;
  const reviewed = slack
    ? !needsReload && changed && (links.length === 0 || (review?.stamp === stamp && review.valid && attested))
    : !needsReload && review?.stamp === stamp && review.valid;
  // The server decides the source's total, counting a link to an item it holds once; its
  // refusal of a total over the cap keeps the review.
  const problems = sourceLinkProblems(source.kind, links);
  // The server refuses removing every item: a source with none is retired instead.
  if (rows > 0 && removals === rows && links.length === 0)
    problems.push("A source keeps at least one item: retire the source to remove them all.");

  const run = async (save: boolean) => {
    if (!current() || !allowed || needsReload || running.current || !changed || problems.length || (save && !reviewed))
      return;
    running.current = true;
    setBusy(save ? "save" : "preview");
    setError(null);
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
        } else if (slack && matches && links.length) {
          await checkChannels(controller.signal);
        }
      } else {
        const out = await updateKnowledgeSource({ org, namespace }, source.name, {
          ...(links.length ? { add_links: links } : {}),
          ...(selected.length ? { remove_items: selected } : {}),
          // A channel is removed by its id alone: its `read_from` is the server's.
          ...(selectedChannels.length
            ? { remove_items: selectedChannels.map((c) => ({ type: "channel", id: c.id })) }
            : {}),
          ...switched,
          ...(slack && links.length ? { members_notified: true } : {}),
        });
        if (!current()) return;
        if (slack && links.length && notApplied(out, ["members_notified"]).length) {
          // An older build served the call without the statement: the dialog stays.
          setError(MEMBERS_NOTIFIED_NOT_APPLIED);
          return;
        }
        onUpdated();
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

  /** The update's check of the channels a slack source adds: an update naming channels to
   *  add without the statement writes nothing, and answers the notice once every channel is
   *  readable. The switch goes with the links, so the notice says whether a language model
   *  reads the channels after the save; removals are left out, as the notice does not
   *  depend on them. */
  const checkChannels = async (signal: AbortSignal) => {
    try {
      await updateKnowledgeSource({ org, namespace }, source.name, { add_links: links, ...switched }, { signal });
    } catch (e) {
      if (!current()) return;
      if (!noticeAsked(e)) throw e;
      const named = Array.isArray(e.detail.channels) ? e.detail.channels : [];
      setAsked({
        stamp,
        notice: typeof e.detail.notice === "string" ? e.detail.notice : "",
        names: named.map((c) => channelName((c ?? {}) as { id: string; name: string })),
      });
    }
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
            ? "Add channel links or remove selected channels from this source."
            : "Add channel links, remove selected channels, or turn decision mining on or off for this source."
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
              busy !== null || needsReload || !allowed || !changed || problems.length > 0 || (slack && !links.length)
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
                miningChanged && `decision mining turned ${mining ? "on" : "off"}`,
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
          days={source.backfill_days ?? 0}
          checked={attested}
          onChange={(v) => setTicked(v ? stamp : null)}
          disabled={busy !== null}
        />
      )}
      {refusal && <SlackRefusal lines={refusal} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
