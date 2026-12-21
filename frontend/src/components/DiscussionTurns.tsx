import { useEffect, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { type DiscussionDocument, type DiscussionTurn, getKnowledge, type Identity } from "../api";
import { type LowConfidenceSpan, lowConfidenceLine, offsetText, spanPieces, turnLink } from "../lib/discussion";
import { cursorFiltersChanged, errorLine } from "../lib/errorWords";
import { RECORDING_LINKS_OFF, ZOOM_PASSCODE_LINE } from "../lib/knowledgeSources";
import { MarkedPieces } from "./SpanMark";
import { Alert } from "./ui";
import { ExternalLink } from "./ui/ExternalLink";
import { ListTime } from "./ui/ListTime";

interface Props {
  place: Pick<Identity, "org" | "namespace">;
  sourceUri: string;
  /** The `discussion` of the preview's own read, which carries no turns: shown until the
   *  list's first page answers. */
  discussion: DiscussionDocument;
  /** The document's link in its store (a Meet export's Drive file). */
  sourceLink?: string | null;
  /** Whether the recording source the document is a copy of has its recording links on,
   *  as the Library's source lists answer it; absent or null for a document of no
   *  recording source, from a server that does not say, or when the list cannot be read. */
  recordingLinks?: boolean | null;
}

/** The text and fields of the read that answered the first page. Each later page is of the
 *  same revision (its cursor is bound to it), so every turn's range is sliced from this text,
 *  never from the preview's own read, which a write between the two may have left behind. */
interface Served {
  content: string;
  discussion: DiscussionDocument;
}

const PRECISION_LINE: Record<string, string> = {
  marker: "Times are the transcript's time markers; turns have no end time.",
  section: "This transcript has no turn times yet: citations name its 5-minute section.",
};
const NO_CONFIDENCE = "This store gives no confidence scores.";

/** The meeting's or chat's turns in the Library preview: who spoke, where in the recording and
 *  when, a page of the server's at a time. The text stays the document's own: each turn shows
 *  its range of it, the words its transcript's vendor scored low marked and listed under it. */
export function DiscussionTurns({ place, sourceUri, discussion, sourceLink, recordingLinks }: Props) {
  const [served, setServed] = useState<Served | null>(null);
  const [turns, setTurns] = useState<DiscussionTurn[]>([]);
  // Each page serves the spans of its own turns.
  const [spans, setSpans] = useState<LowConfidenceSpan[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [unsupported, setUnsupported] = useState(false);
  const [failure, setFailure] = useState("");

  const clear = () => {
    setServed(null);
    setTurns([]);
    setSpans([]);
    setCursor(null);
  };

  const read = async (turnsCursor: string | undefined, signal?: AbortSignal) => {
    setLoading(true);
    setFailure("");
    try {
      const doc = await getKnowledge(place, sourceUri, { includeTurns: true, turnsCursor, signal });
      if (doc.ignored_args?.includes("include_turns")) {
        setUnsupported(true);
        return;
      }
      const page = doc.discussion?.turns ?? [];
      if (!turnsCursor) setServed(doc.discussion ? { content: doc.content ?? "", discussion: doc.discussion } : null);
      setTurns((was) => (turnsCursor ? [...was, ...page] : page));
      const marked = doc.discussion?.low_confidence_spans ?? [];
      setSpans((was) => (turnsCursor ? [...was, ...marked] : marked));
      setCursor(doc.discussion?.next_turns_cursor ?? null);
    } catch (e) {
      if (signal?.aborted) return;
      // A write since the first page moved the revision the cursor is bound to: the list
      // starts again from the new revision's first page and text.
      if (turnsCursor && cursorFiltersChanged(e)) {
        clear();
        await read(undefined);
        return;
      }
      setFailure(errorLine(e, { read: true }));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  };

  // Read again only for another document: the preview keys this list by its revision.
  useEffect(() => {
    const ctl = new AbortController();
    clear();
    setUnsupported(false);
    void read(undefined, ctl.signal);
    return () => ctl.abort();
  }, [place.org, place.namespace, sourceUri]);

  const shown = served?.discussion ?? discussion;
  const meeting = shown.kind === "meeting";
  // A recording source's switch: off says why the turns carry no link; on, its Zoom link
  // may ask people outside the host's account for the passcode.
  const links = meeting ? recordingLinks : null;
  const files = shown.recording_files;
  // A meeting's link is the same for every turn, so it is shown once, above the list.
  const shared = meeting && turns.length ? turnLink(turns[0], shown, { source_link: sourceLink }) : null;
  const named = shown.participants.filter((p) => p.name);

  return (
    <section aria-labelledby="discussion-turns-heading" className="mt-4 border-t border-border pt-3">
      <h3 id="discussion-turns-heading" className="text-sm font-medium text-text px-1">
        Turns
      </h3>
      {PRECISION_LINE[shown.time_precision] && (
        <p className="text-xs text-text-muted px-1 mt-1">{PRECISION_LINE[shown.time_precision]}</p>
      )}
      {meeting && !shown.confidence_available && <p className="text-xs text-text-muted px-1 mt-1">{NO_CONFIDENCE}</p>}
      {files > 1 && (
        <p className="text-xs text-text-muted px-1 mt-1">
          This meeting has {files} recordings because recording was stopped and started. Each plays from 0:00 on the
          recording page, so times name the recording.
        </p>
      )}
      {named.length > 0 && (
        <p className="text-xs text-text px-1 mt-1">
          Participants: {named.map((p) => (p.email ? `${p.name} (${p.email})` : p.name)).join(", ")}
        </p>
      )}
      {links === false && !shown.recording_link && (
        <p className="text-xs text-text-muted px-1 mt-1">{RECORDING_LINKS_OFF}</p>
      )}
      {shared && (
        <div className="text-xs px-1 mt-2">
          <ExternalLink href={shared.href} size="sm">
            {shared.label}
          </ExternalLink>
          {shared.label === "Open recording" && <span className="text-text-muted ml-2">Opens at the start.</span>}
          {links === true && shared.label === "Open recording" && (
            <p className="text-text-muted mt-1">{ZOOM_PASSCODE_LINE}</p>
          )}
        </div>
      )}
      {unsupported && <p className="text-xs text-text-muted px-1 mt-2">This server lists no turns yet.</p>}
      {failure && <Alert role="alert" className="mt-2" state="danger" size="small" text={failure} />}
      {served && turns.length > 0 && (
        <ol className="mt-2 divide-y divide-border">
          {turns.map((t) => (
            <TurnRow
              key={t.turn_id}
              turn={t}
              discussion={served.discussion}
              content={served.content}
              spans={spans}
              link={meeting ? null : turnLink(t, served.discussion, { source_link: sourceLink })}
            />
          ))}
        </ol>
      )}
      {cursor && !unsupported && (
        <Button
          type="secondary"
          htmlType="button"
          className="mt-2"
          disabled={loading}
          onClick={() => void read(cursor)}
        >
          Show more turns
        </Button>
      )}
    </section>
  );
}

function TurnRow({
  turn,
  discussion,
  content,
  spans,
  link,
}: {
  turn: DiscussionTurn;
  discussion: DiscussionDocument;
  content: string;
  spans: LowConfidenceSpan[];
  link: { label: string; href: string } | null;
}) {
  const at = turn.offset_start_ms;
  const where =
    discussion.kind === "meeting" && at !== null
      ? offsetText(at, discussion.time_precision, turn.recording_file, discussion.recording_files)
      : "";
  const own = spans.filter((s) => turn.char_start <= s.char_start && s.char_start < turn.char_end);
  const unsure = lowConfidenceLine(content, own, [turn], discussion);
  return (
    <li className="px-1 py-2 text-xs">
      <div className="flex flex-wrap items-baseline gap-x-2 text-text-muted">
        <strong className="text-text font-medium">{turn.speaker || "(no speaker)"}</strong>
        {turn.author_kind === "bot" && <Badge text="Bot" state="neutral" size="sm" />}
        {where && <span>{where}</span>}
        <ListTime time={turn.said_at} quiet />
        {link && (
          <ExternalLink href={link.href} size="sm">
            {link.label}
          </ExternalLink>
        )}
      </div>
      <p className="mt-1 text-text line-clamp-2 whitespace-pre-line">
        <MarkedPieces pieces={spanPieces(content, turn.char_start, turn.char_end, own)} />
      </p>
      {unsure && <p className="mt-1 text-text-muted">{unsure}</p>}
    </li>
  );
}
