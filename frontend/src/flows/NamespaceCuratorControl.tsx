import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import type { NamespaceInfo, NamespaceRegisterFields } from "../api";
import { curatorStatus, type CuratorStatus } from "../api/curator";
import { UnmetSetup, curatorAllowance } from "../components/CuratorSetup";
import { useAbortableEffect } from "../lib/hooks";
import { NAMESPACE_FIELD_LABELS } from "../lib/namespaceFields";
import { isOwnPlace } from "../lib/namespace";
import { oneOf } from "../lib/oneOf";
import { useOpReason } from "../lib/useOpReason";

interface Props {
  org: string;
  namespace: NamespaceInfo;
  locked: boolean;
  save: (patch: Partial<NamespaceRegisterFields>) => Promise<unknown>;
}

// The modes this dashboard sets, with the words the control shows for each.
const MODES = [
  ["off", "Off"],
  ["findings", "Findings only, no model"],
  ["assist", "Findings, opinions and drafts, uses a model"],
] as const;

// What an admin is told wherever the mode is set, in the server's words
// (server/memory/domain/curator.py); the list of what is sent follows it.
const MODEL_SCOPE = "In this mode the curator sends content of this namespace to the deployment's model provider";

/** What the read of the curator's prerequisites and budget answered: null while it is out,
 *  "failed" when it gave no answer. */
type Needs = CuratorStatus | "failed" | null;

/** What `assist` sends to a model (what an opinion reads, then what a drafted answer
 *  reads), what a day of it may cost and what the curator still needs here, said before
 *  the mode is saved. `onSave` is set while the choice is not
 *  saved yet. */
function AssistNote({
  needs,
  locked,
  onSave,
  onCancel,
}: {
  needs: Needs | undefined;
  locked: boolean;
  onSave?: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="mt-2 space-y-2 rounded-md border border-border p-3 text-sm" data-testid="curator-assist">
      <p className="m-0">{MODEL_SCOPE}:</p>
      <ul className="m-0 list-disc space-y-0.5 pl-5">
        <li>the namespace's guide;</li>
        <li>the text of each pending proposal of its shared scope that is not marked high, cut to 2,000 characters;</li>
        <li>the questions people keep asking that no search answered;</li>
        <li>the text of open missing-knowledge reports, cut to 600 characters;</li>
        <li>the passages of its shared documents that answer them;</li>
        <li>
          each reported fact of its shared scope that is not marked high, with the words of the report about it and the
          passages of its shared documents on the subject.
        </li>
      </ul>
      <p className="m-0 text-text-muted">
        The model's answer is an opinion for the reviewer: it accepts and rejects nothing. An answer it drafts to a
        question waits in the Review queue until an admin accepts it. A correction it prepares for a reported fact
        changes nothing until a person accepts it.
      </p>
      {needs === null && (
        <p role="status" className="m-0 text-text-muted">
          Checking what the curator still needs here…
        </p>
      )}
      {needs === "failed" && (
        <p className="m-0 text-text-muted">
          What the curator still needs here could not be read. The Review queue's Curator tab lists it.
        </p>
      )}
      {needs && needs !== "failed" && (
        <>
          {needs.budget && <p className="m-0">{curatorAllowance(needs.budget)}</p>}
          {/* The choice here is the mode's entry. */}
          <UnmetSetup entries={(needs.setup ?? []).filter((s) => !s.met && s.code !== "mode")} />
        </>
      )}
      {onSave && (
        <div className="flex gap-2">
          {/* Held until the read answers, so what is unmet is said before the save. */}
          <Button type="primary" htmlType="button" onClick={onSave} disabled={locked || needs === null}>
            Save
          </Button>
          <Button type="secondary" htmlType="button" onClick={onCancel} disabled={locked}>
            Cancel
          </Button>
        </div>
      )}
    </div>
  );
}

/** A memory namespace's curator mode, in the settings dialog. A pick of Off or Findings
 *  only saves at once. A pick of the mode that uses a model first says what it sends, what
 *  it may spend and what it still needs, and saves from there. */
export function NamespaceCuratorControl({ org, namespace, locked, save }: Props) {
  const stored = namespace.curator_mode || "off";
  // The server refuses every mode but off on a person's own namespace.
  const personal = isOwnPlace(namespace.namespace, namespace.owner_email);
  // `assist` was picked and is not saved yet.
  const [picking, setPicking] = useState(false);
  const pending = picking && stored !== "assist";
  const shown = pending ? "assist" : stored;
  // A caller below the report's role is told what the mode sends, without the read.
  const reads = useOpReason("curator.status", namespace.namespace) === null;
  const [needs, setNeeds] = useState<Needs>(null);
  useAbortableEffect(
    (signal, live) => {
      setNeeds(null);
      if (shown !== "assist" || !reads) return;
      curatorStatus({ org, namespace: namespace.namespace }, { limit: 1, sections: ["budget"], signal })
        .then((r) => live() && setNeeds(r))
        .catch(() => live() && setNeeds("failed"));
    },
    [org, namespace.namespace, shown, reads],
  );
  // A stored mode this dashboard does not set is listed by its name, so the control shows
  // what is stored. No save sends the mode unless a pick here changes it.
  const options = [
    ...MODES.map(([value, label]) => ({ value: value as string, label: label as string })),
    ...(MODES.some(([value]) => value === stored) ? [] : [{ value: stored, label: stored }]),
  ];

  return (
    <div>
      {/* A Select, as the dialog's other single choices are: a pick that sends nothing to a
          model saves. */}
      <Select
        label={NAMESPACE_FIELD_LABELS.curator_mode}
        value={shown}
        disabled={locked || personal}
        triggerProps={{ "aria-describedby": "ns-curator-hint" }}
        onSelect={(v) => {
          const next = oneOf(
            MODES.map(([value]) => value),
            v,
          );
          if (!next) return;
          setPicking(next === "assist");
          if (next !== "assist" && next !== stored) void save({ curator_mode: next });
        }}
        options={options}
      />
      <p id="ns-curator-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
        {personal
          ? "A person's own namespace is never read by the curator, so it stays off."
          : "With findings, a scheduled pass reports what in this namespace needs a person: the proposal queue, the facts that need a second look, the startup budget and the facts to pin or unpin. It calls no model and changes no fact. With opinions and drafts, a pass also asks the deployment's model whether each pending proposal fits this namespace's guide, and to draft an answer to a question people keep asking, or to an open missing-knowledge report, from a shared document that answers it; an opinion decides nothing, and a draft is a fact only once an admin accepts it. A pass runs only where the operator of this deployment has turned the curator on."}
      </p>
      {shown === "assist" && (
        <AssistNote
          needs={reads ? needs : undefined}
          locked={locked}
          onSave={pending ? () => void save({ curator_mode: "assist" }) : undefined}
          onCancel={() => setPicking(false)}
        />
      )}
    </div>
  );
}
