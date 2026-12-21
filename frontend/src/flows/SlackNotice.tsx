/**
 * The notice a person posts in each channel of a slack source before they say its
 * members were told, and the checkbox that says it. The notice is Loom's text, with the
 * contact the form holds appended, read-only, with Copy notice; without a text (a read
 * the server needed failed) it says so and the checkbox stays off.
 */
import { useId } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { CopyButton } from "../components/CopyButton";
import { Alert } from "../components/ui/Alert";
import { ExternalLink } from "../components/ui";
import { docsUrl } from "../lib/docsLinks";
import {
  ATTESTATION_HELP,
  attestationLabel,
  channelPhrase,
  noticeChangedLead,
  noticeWithContact,
  TICK_ONCE_POSTED,
} from "../lib/knowledgeSources";

/** Shown in place of a notice the server could not build. */
export const NO_NOTICE = "Loom could not build the notice. Check again.";

export function SlackNotice({
  notice,
  names,
  contact = "",
  lead,
  id,
}: {
  notice: string;
  /** The channels the notice is for, as a sentence names them ("#design"). */
  names: readonly string[];
  contact?: string;
  /** The line above the text; by default where to post it. */
  lead?: string;
  /** The text's id, which the statement's checkbox names in its `aria-describedby`. */
  id?: string;
}) {
  if (!notice) return <Alert state="warning" text={NO_NOTICE} />;
  const text = noticeWithContact(notice, contact);
  return (
    <section aria-label="Notice to post in each channel" className="space-y-2 text-sm">
      <h3 className="text-sm font-medium">Notice to post in each channel</h3>
      <p className="text-xs text-text-muted">
        {lead ?? `Post this in ${channelPhrase(names)} before you tick the box below.`}
      </p>
      <pre id={id} className="whitespace-pre-wrap break-words rounded bg-surface-2 p-2 font-sans text-xs">
        {text}
      </pre>
      <CopyButton text={text} label="Copy notice" />
    </section>
  );
}

/** The notice a saved change rewrote (the opt-out reaction, retention or mining), shown
 *  once in the dialog that saved the change; Done closes the dialog. Nothing records that
 *  it was posted. */
export function NoticeChanged({
  notice,
  names,
  onDone,
}: {
  notice: string;
  /** The source's readable channels. */
  names: readonly string[];
  onDone: () => void;
}) {
  return (
    <div className="space-y-2">
      <SlackNotice notice={notice} names={names} lead={noticeChangedLead(names)} />
      <div className="flex justify-end">
        <Button type="primary" htmlType="button" onClick={onDone}>
          Done
        </Button>
      </div>
    </div>
  );
}

/** The notice, then the person's statement that they posted it in each channel: off
 *  while there is no notice, and with a line under it until it is ticked. */
export function SlackAttestation({
  notice,
  names,
  contact = "",
  days,
  checked,
  onChange,
  disabled = false,
  again = false,
}: {
  notice: string;
  names: readonly string[];
  contact?: string;
  /** The source's days of earlier threads. */
  days: number;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  /** The channels are read again. */
  again?: boolean;
}) {
  const base = useId();
  const noticeId = `${base}-notice`;
  const helpId = `${base}-help`;
  const untickedId = `${base}-unticked`;
  const described = [helpId, notice ? noticeId : "", checked ? "" : untickedId].filter(Boolean).join(" ");
  return (
    <>
      <SlackNotice notice={notice} names={names} contact={contact} id={noticeId} />
      <div>
        <Checkbox
          label={attestationLabel(names, days, again)}
          checked={checked}
          disabled={disabled || !notice}
          onCheckedChange={(v) => onChange(v === true)}
          aria-describedby={described}
        />
        {/* A div: the link's icon is a block element, which a paragraph may not hold. */}
        <div id={helpId} className="mt-1 text-xs text-text-muted">
          {ATTESTATION_HELP}{" "}
          <ExternalLink href={docsUrl("guides/slack-channels.md")} size="sm">
            Slack setup guide
          </ExternalLink>
        </div>
        {!checked && (
          <p id={untickedId} className="text-xs text-text-muted">
            {TICK_ONCE_POSTED}
          </p>
        )}
      </div>
    </>
  );
}

/** A refused slack check, add or update, one line per failure (`slackRefusalLines`). The
 *  alert wraps the list, so the list keeps its own role. */
export function SlackRefusal({ lines }: { lines: string[] }) {
  return (
    <div role="alert" className="text-sm text-danger">
      <ul className="list-disc pl-5">
        {lines.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
    </div>
  );
}
