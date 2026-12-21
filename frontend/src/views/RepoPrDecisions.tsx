/**
 * A repository's PR decision switches, in its card's Settings: the group **Decisions and
 * pull requests**. The server sends `pr_decisions` only to a caller that
 * `code.repo.set_pr_decisions` admits on the trunk, and that answer alone opens Settings
 * for it, so only a maintainer sees the group.
 *
 * Each switch saves at once (`code.repo.set_pr_decisions`, sending only the switch it
 * changed), with its effect sentence under it as its description; turning read-back on asks
 * first, with that sentence and the lines that say why it cannot take effect. The
 * repositories listing serves the switches from a cached status, so the card keeps what a
 * save stored, with the time the answer names, and passes it in `entry` over a row set
 * before that time, through a fold. A refusal is shown under the group and the switch shows
 * `entry` again; either way the switch keeps the focus. A server a release behind keeps no
 * read-back switch: its listing sends none, so the switch is not shown, and a save that
 * reaches one says the switch was not saved. The Review line counts the undecided
 * decisions read back from merged PRs and links them on the trunk's Memories page.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { Switch } from "@clickhouse/click-ui/Switch";
import { setCodePrDecisions, type CodeRepoPrDecisions } from "../api";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui";
import { docsCount, docsText } from "../lib/docsText";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { NotAppliedError, notAppliedLine, requireApplied } from "../lib/notApplied";
import { navigationHref } from "../lib/state";

const GROUP = "Decisions and pull requests";
const OFFERS = "Decisions blocks in PR descriptions";
const READ_BACK = "Read decisions from merged PR descriptions";
// The Memories page's address keys for the trunk's undecided decisions from merged PRs.
const REVIEW_QUERY = { stage: "proposed", tag: "source-kind:pr_description" };

/** The switches as the op stored them, and when. */
export type StoredSwitches = Pick<CodeRepoPrDecisions, "offers" | "read_back" | "read_back_since" | "set_at">;

type Field = "offers" | "read_back";
// The words each switch shows, for a save an older server ignored.
const LABELS: Record<Field, string> = { offers: OFFERS, read_back: READ_BACK };

/** A server a release behind does not read `read_back`: sent alone, it finds no switch to set. */
const noSwitchToSet = (e: unknown) => e instanceof ApiError && e.status === 422 && e.code === "NOTHING_TO_SET";

export function RepoPrDecisions({
  org,
  repo,
  entry,
  busy,
  onSaved,
}: {
  org: string;
  repo: string;
  entry: CodeRepoPrDecisions;
  /** Another write of the card is out. */
  busy: boolean;
  /** The op stored the switches. */
  onSaved: (stored: StoredSwitches) => void;
}) {
  // The switch being saved and the value it is saved to.
  const [pending, setPending] = useState<{ field: Field; on: boolean } | null>(null);
  const [error, setError] = useState("");
  // A save an older server answered without the switch: the switch shows what is stored.
  const [unapplied, setUnapplied] = useState("");
  const id = useId();
  const offersToggle = useRef<HTMLButtonElement>(null);
  const readBackToggle = useRef<HTMLButtonElement>(null);
  // The switch whose save ended: read after the commit that clears `pending`, which enables it.
  const justStored = useRef<Field | null>(null);
  const saving = pending !== null;
  useEffect(() => {
    const field = justStored.current;
    if (saving || !field) return;
    justStored.current = null;
    // Lost: on nothing, on the body, or on a disabled control. A focus the person moved to
    // an enabled control while the save ran stays there.
    const active = document.activeElement;
    if (!active || active === document.body || active.matches(":disabled"))
      (field === "offers" ? offersToggle : readBackToggle).current?.focus();
  }, [saving]);

  const inactive = entry.inactive_lines ?? [];
  const notReading = entry.read_back === true && inactive.length > 0;

  const save = async (field: Field, on: boolean) => {
    if (
      field === "read_back" &&
      on &&
      !(await confirmAction({
        title: `${READ_BACK}?`,
        message: [entry.effects.read_back ?? "", ...inactive].join(" "),
        confirmLabel: "Turn on",
      }))
    )
      return;
    setPending({ field, on });
    setError("");
    setUnapplied("");
    try {
      const answer = await setCodePrDecisions(org, entry.namespace, { [field]: on });
      requireApplied("code.repo.set_pr_decisions", answer, [field], { labels: LABELS });
      toast(
        field === "offers"
          ? `Decisions blocks are ${answer.offers ? "on" : "off"} for ${repo}`
          : answer.read_back
            ? `Read-back is on for ${repo}: PRs merged from now on are read`
            : `Read-back is off for ${repo}`,
        "ok",
      );
      // An answer without the read-back fields (a server a release behind) passes on the
      // ones the card shows: the card replaces what it holds with what a save stored.
      const readBack = answer.read_back === undefined ? entry : answer;
      onSaved({
        offers: answer.offers,
        ...(readBack.read_back === undefined
          ? {}
          : { read_back: readBack.read_back, read_back_since: readBack.read_back_since ?? "" }),
        set_at: answer.set_at,
      });
    } catch (e) {
      if (e instanceof NotAppliedError) setUnapplied(e.message);
      else if (field === "read_back" && noSwitchToSet(e)) setUnapplied(notAppliedLine([field], { labels: LABELS }));
      else setError(humanizeError(e));
    } finally {
      justStored.current = field;
      setPending(null);
    }
  };

  const checked = (field: Field) => (pending?.field === field ? pending.on : entry[field] === true);

  return (
    <fieldset aria-busy={saving || undefined} className="m-0 min-w-0 space-y-2 border-0 p-0">
      <legend className="mb-1.5 block p-0 text-sm font-semibold">{GROUP}</legend>
      <Switch
        ref={offersToggle}
        checked={checked("offers")}
        onCheckedChange={(on) => void save("offers", on === true)}
        disabled={busy || saving}
        aria-describedby={`${id}-offers`}
        label={OFFERS}
        orientation="horizontal"
        dir="start"
      />
      <p id={`${id}-offers`} className="text-xs text-text-muted">
        {entry.effects.offers}
      </p>
      {entry.read_back !== undefined && (
        <>
          <Switch
            ref={readBackToggle}
            checked={checked("read_back")}
            onCheckedChange={(on) => void save("read_back", on === true)}
            disabled={busy || saving}
            aria-describedby={notReading ? `${id}-read-back ${id}-not-reading` : `${id}-read-back`}
            label={READ_BACK}
            orientation="horizontal"
            dir="start"
          />
          <p id={`${id}-read-back`} className="text-xs text-text-muted">
            {entry.effects.read_back}
          </p>
          {notReading && (
            <div id={`${id}-not-reading`} className="space-y-0.5 text-xs text-warn">
              {inactive.map((line) => (
                <p key={line}>{line}</p>
              ))}
            </div>
          )}
        </>
      )}
      {unapplied && <Alert role="status" state="warning" size="small" text={unapplied} />}
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {entry.undecided !== 0 && (
        <p className="text-xs">
          {entry.undecided === null
            ? docsText("ui.repo.pr_undecided_unread")
            : docsCount("ui.repo.pr_undecided", entry.undecided)}
          <Link href={navigationHref("memories", REVIEW_QUERY, entry.namespace)} size="sm">
            {docsText("ui.repo.review")}
          </Link>
        </p>
      )}
    </fieldset>
  );
}
