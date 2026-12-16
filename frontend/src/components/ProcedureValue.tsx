import type { ReactNode } from "react";
import { isRecord } from "../lib/guards";
import { SectionHeading } from "./ui/SectionHeading";
import { Summary } from "./ui/Summary";

const text = (value: unknown) => (typeof value === "string" ? value.trim() : "");
const count = (value: unknown) =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;

function readValue(value: unknown) {
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch {
      return null;
    }
  }
  return isRecord(value) ? value : null;
}

function readSteps(value: unknown) {
  const steps = Array.isArray(value) ? value.map(text).filter(Boolean) : [];
  return steps.map((label, position) => ({ label, key: `${position}:${label}` }));
}

interface WorkflowNode {
  id: string;
  label: string;
  tool: string;
  deadEnd: boolean;
  incoming: number;
}

function readGraph(value: unknown) {
  const nodes = new Map<string, WorkflowNode>();
  const outgoing = new Map<string, Transition[]>();
  if (!isRecord(value)) return { flow: [], outgoing, starts: new Set<string>(), showIds: false };
  const labels = new Set<string>();
  for (const node of Array.isArray(value.nodes) ? value.nodes : []) {
    if (!isRecord(node) || typeof node.id !== "string" || !node.id || nodes.has(node.id)) continue;
    const { id } = node;
    const tool = text(node.tool) || (node.kind === "action" ? id : "");
    const label = text(node.text) || tool || id;
    nodes.set(id, { id, label, tool, deadEnd: node.dead_end === true, incoming: 0 });
    labels.add(label);
  }
  for (const edge of Array.isArray(value.edges) ? value.edges : []) {
    if (!isRecord(edge) || typeof edge.src !== "string" || typeof edge.dst !== "string") continue;
    const { src, dst } = edge;
    const destination = nodes.get(dst);
    if (!nodes.has(src) || !destination) continue;
    destination.incoming += 1;
    const transitions = outgoing.get(src) ?? [];
    transitions.push({
      key: `${src}:${dst}:${transitions.length}`,
      destination,
      condition: text(edge.condition),
      guidance: text(edge.guidance),
      pitfalls: text(edge.pitfalls),
      explicitBranch: edge.kind === "branch",
      ok: count(edge.ok_weight),
      fail: count(edge.fail_weight),
    });
    outgoing.set(src, transitions);
  }
  const flow = [...nodes.values()].filter(({ incoming }) => incoming === 0);
  const starts = new Set(flow.filter(({ deadEnd }) => !deadEnd).map(({ id }) => id));
  for (const node of flow) {
    for (const { destination } of outgoing.get(node.id) ?? []) {
      destination.incoming -= 1;
      if (destination.incoming === 0) flow.push(destination);
    }
  }
  // Show steps blocked by cycles after the ordered part of the graph.
  const ordered = new Set(flow);
  for (const node of nodes.values()) {
    if (!ordered.has(node)) flow.push(node);
  }
  return {
    flow: [...flow.filter(({ deadEnd }) => !deadEnd), ...flow.filter(({ deadEnd }) => deadEnd)],
    outgoing,
    starts,
    showIds: labels.size < nodes.size,
  };
}

interface Transition {
  key: string;
  destination: WorkflowNode;
  condition: string;
  guidance: string;
  pitfalls: string;
  explicitBranch: boolean;
  ok: number | null;
  fail: number | null;
}

function traversalSummary({ ok, fail }: Transition) {
  if (ok === null || fail === null || ok + fail === 0) return null;
  return `Traversals by run outcome · Successful ${ok.toLocaleString()} · Unsuccessful ${fail.toLocaleString()}`;
}

function isNextStep(edge: Transition | undefined, next: string | undefined) {
  if (!edge) return next === undefined;
  return (
    edge.destination.id === next &&
    !edge.explicitBranch &&
    !edge.condition &&
    !edge.guidance &&
    !edge.pitfalls &&
    !traversalSummary(edge)
  );
}

function StepId({ id }: { id: string }) {
  return (
    <p className="text-xs text-text-muted">
      Step ID <code>{id}</code>
    </p>
  );
}

function TransitionList({ transitions, showIds }: { transitions: Transition[]; showIds: boolean }) {
  return (
    <ul aria-label="Next steps" className="mt-2 space-y-2 border-l border-border pl-3">
      {transitions.map((edge) => {
        const evidence = traversalSummary(edge);
        const { id, label, deadEnd } = edge.destination;
        return (
          <li key={edge.key} className="space-y-1">
            {edge.condition && <p className="text-text-muted">{edge.condition}</p>}
            <p>
              <span className="text-text-muted">{deadEnd ? "Inactive step " : "Go to "}</span>
              {label}
            </p>
            {showIds && <StepId id={id} />}
            {edge.guidance && <p className="text-text-muted">{edge.guidance}</p>}
            {edge.pitfalls && <p className="text-text-muted">Watch for {edge.pitfalls}</p>}
            {evidence && <p className="text-xs text-text-muted">{evidence}</p>}
          </li>
        );
      })}
    </ul>
  );
}

export function ProcedureValue({ value, stored }: { value: unknown; stored: ReactNode }) {
  const body = readValue(value);
  if (!body) return stored;
  const steps = readSteps(body.steps);
  const { flow, outgoing, starts, showIds } = readGraph(body.graph);
  if (steps.length === 0 && flow.length === 0) return stored;

  const sameSteps = steps.length === flow.length && steps.every(({ label }, index) => label === flow[index].label);
  const linear = flow.every(({ id, tool, deadEnd }, index) => {
    const edges = outgoing.get(id) ?? [];
    return !tool && !deadEnd && edges.length <= 1 && isNextStep(edges[0], flow[index + 1]?.id);
  });
  const outline = steps.length > 0 && (linear || !sameSteps);
  const showFlow = flow.length > 0 && (!linear || !sameSteps);
  const revision = count(body.revision);
  const pending = isRecord(body.pending_revision) && count(body.pending_revision.prior_revision) !== null;
  const stats = isRecord(body.run_stats) ? body.run_stats : {};
  const total = count(stats.total);
  const ok = count(stats.ok);
  const situation = text(body.situation);

  return (
    <div className="space-y-4 break-words text-sm text-text">
      <div className="space-y-1">
        <SectionHeading label={text(body.name) || "Procedure"} />
        {!!revision && (
          <p className="text-xs text-text-muted">
            Revision {revision}
            {pending && " · Under evaluation"}
          </p>
        )}
      </div>
      {situation && (
        <div className="space-y-1">
          <SectionHeading label="When to use it" level={4} />
          <p className="whitespace-pre-wrap">{situation}</p>
        </div>
      )}
      {outline && (
        <div className="space-y-1">
          <SectionHeading label={showFlow ? "Outline" : "Steps"} level={4} />
          <ol className="list-decimal space-y-1 whitespace-pre-wrap pl-5">
            {steps.map(({ label, key }) => (
              <li key={key}>{label}</li>
            ))}
          </ol>
        </div>
      )}
      {showFlow && (
        <div className="space-y-2">
          <SectionHeading label="Workflow" level={4} />
          {starts.size === 0 && flow.some(({ deadEnd }) => !deadEnd) && (
            <p className="text-text-muted">This workflow has no designated starting step.</p>
          )}
          <ul className="space-y-3 rounded-lg border border-border bg-surface-2 p-3">
            {flow.map(({ id, label, tool, deadEnd }) => {
              const transitions = outgoing.get(id);
              return (
                <li key={id} className="whitespace-pre-wrap">
                  <p className="font-medium">
                    {deadEnd && <span className="text-xs text-text-muted">Inactive </span>}
                    {starts.has(id) && <span className="text-xs text-text-muted">Start </span>}
                    {tool === label ? <code>{tool}</code> : label}
                  </p>
                  {showIds && <StepId id={id} />}
                  {tool && tool !== label && (
                    <p className="text-xs text-text-muted">
                      Tool <code>{tool}</code>
                    </p>
                  )}
                  {transitions && <TransitionList transitions={transitions} showIds={showIds} />}
                </li>
              );
            })}
          </ul>
        </div>
      )}
      {total !== null && ok !== null && ok <= total && (
        <div className="space-y-1">
          <SectionHeading label="Run evidence" level={4} />
          <p>
            {total === 0
              ? "No run outcomes summarized yet."
              : `${ok.toLocaleString()} of ${total.toLocaleString()} summarized runs succeeded.`}
          </p>
        </div>
      )}
      <details>
        <Summary>Stored value</Summary>
        <div className="mt-2">{stored}</div>
      </details>
    </div>
  );
}
