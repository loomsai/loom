/**
 * The Private channels section of a slack add with a shared credential. It is shown only
 * where the deployment lets a slack source read private channels (`knowledge.source.list`'s
 * `slack_private_channels`) and `namespace.get` answers the place restricted. Where it
 * answers standard, one line says how a person restricts the place; while that read is out
 * or failed, nothing is shown, and the server refuses a private source there either way.
 */
import { useState } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { getNamespace } from "../api";
import { CopyButton } from "../components/CopyButton";
import { ExternalLink } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { docsUrl } from "../lib/docsLinks";
import { useAbortableEffect } from "../lib/hooks";
import { SLACK_PRIVATE_WORDS as WORDS, type PrivateAccess, type SourceForm } from "../lib/knowledgeSources";
import type { SetField } from "./SourceRegistrationFields";

export type Classification = "standard" | "restricted";

/** The place's classification as `namespace.get` answers it, read once `enabled` holds;
 *  null while the read is out, after it failed, and while not enabled. */
export function useClassification(org: string, namespace: string, enabled: boolean): Classification | null {
  const [read, setRead] = useState<{ key: string; classification: Classification | null } | null>(null);
  const key = JSON.stringify([org, namespace]);
  useAbortableEffect(
    async (signal, live) => {
      if (!enabled || read?.key === key) return;
      let classification: Classification | null = null;
      try {
        const info = await getNamespace({ org, namespace }, { signal });
        classification = info?.classification === "restricted" ? "restricted" : info ? "standard" : null;
      } catch {
        // A failed read shows nothing: the server's checks still refuse.
      }
      if (live()) setRead({ key, classification });
    },
    [enabled, key],
  );
  return enabled && read?.key === key ? read.classification : null;
}

export function SlackPrivateChannels({
  form,
  set,
  namespace,
  title,
  classification,
}: {
  form: SourceForm;
  set: SetField;
  namespace: string;
  /** What the form calls the place. */
  title: string;
  classification: Classification | null;
}) {
  if (classification === null) return null;
  if (classification === "standard") {
    const command = WORDS.command(namespace);
    return (
      <div className="space-y-1.5 text-xs text-text-muted">
        <p>{WORDS.restrict}</p>
        <div className="flex flex-wrap items-center gap-2">
          <code className="font-mono break-all">{command}</code>
          <CopyButton text={command} label="Copy command" />
        </div>
        <ExternalLink href={docsUrl("guides/tokens-and-grants.md", "restrict-a-namespace")} size="sm">
          {WORDS.guide}
        </ExternalLink>
      </div>
    );
  }
  const on = form.privateChannels !== "";
  return (
    <fieldset className="space-y-2">
      <legend className="mb-1.5 block text-xs font-medium text-text-muted">{WORDS.legend}</legend>
      <div>
        <Checkbox
          label={WORDS.read}
          checked={on}
          onCheckedChange={(v) => set("privateChannels", v === true ? "members" : "")}
          aria-describedby="ksrc-private-help"
        />
        <p id="ksrc-private-help" className="mt-1 text-xs text-text-muted">
          {WORDS.readHelp}
        </p>
      </div>
      {on && (
        <ChoiceGroup<PrivateAccess>
          label={WORDS.access}
          value={form.privateChannels || "members"}
          onChange={(v) => set("privateChannels", v)}
          options={[
            { value: "members", label: WORDS.members, hint: WORDS.membersHint },
            { value: "namespace", label: WORDS.namespace(title), hint: WORDS.namespaceHint },
          ]}
        />
      )}
      {form.privateChannels === "namespace" && (
        <Checkbox
          label={WORDS.attest(title)}
          checked={form.audienceAttested}
          onCheckedChange={(v) => set("audienceAttested", v === true)}
        />
      )}
    </fieldset>
  );
}
