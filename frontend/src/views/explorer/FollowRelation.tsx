import { useEffect, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import { transitiveRelations } from "../../api";
import { BusyButton } from "../../components/ui/BusyButton";
import { Loading } from "../../components/ui";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { useStore } from "../../lib/state";

/**
 * FollowRelation — Follow one relation: the closure of a relation the namespace marks
 * transitive, from the walked seed in one direction (`facts.traverse` with `closure`).
 * The picker lists the accepted transitive relations; with none it says where to mark one.
 * While a closure is drawn, Back to the walk restores the graph from before Follow.
 */

export type ClosureDirection = "out" | "in";

export const FOLLOW_HELP =
  "Follows one transitive relation through the facts recorded in memories, not code imports: for code dependencies use code.impact or code.callers.";
export const NONE_MARKED =
  "No relation is marked transitive. An admin marks one in Settings → Structure: open the relation from its name, then Transitive under Graph rules.";
export const CANNOT_FOLLOW = "This server cannot follow one relation yet.";
// facts.traverse's bound on max_nodes, the most `loom ontology closure` can ask for.
const NODES_MAX = 5000;

/** What a closure reached, said by what the direction means. */
export function closureResult(seed: string, relation: string, direction: ClosureDirection, reached: number): string {
  if (reached === 0)
    return direction === "out" ? `${seed} reaches nothing by ${relation}.` : `Nothing reaches ${seed} by ${relation}.`;
  const what = reached === 1 ? "1 entity" : `${reached} entities`;
  const said =
    direction === "out" ? `${seed} reaches ${what}` : `${what} ${reached === 1 ? "reaches" : "reach"} ${seed}`;
  return `${said} by ${relation}, from facts recorded in memories.`;
}

/** The command that reads past the Graph's node limit: the Graph has no control for it. */
export function closureCommand(seed: string, relation: string, direction: ClosureDirection, namespace: string): string {
  const dir = direction === "in" ? " --direction in" : "";
  return `loom ontology closure ${shellWord(relation)} --from ${shellWord(seed)}${dir} --max-nodes N --namespace ${shellWord(namespace)}`;
}

/** A word as a POSIX shell reads it back unchanged: bare when safe, else single-quoted. */
function shellWord(s: string): string {
  return /^[\w@%+=:,./-]+$/.test(s) ? s : `'${s.replaceAll("'", `'"'"'`)}'`;
}

export interface FollowRelationProps {
  identity: { org: string; namespace: string };
  /** The walked seed the closure starts at. */
  seed: string;
  /** The relation being followed, while its read runs. */
  following: string | null;
  /** A closure is drawn: Back to the walk is offered. */
  drawn: boolean;
  /** What the last Follow said beside its result: the node limit, an error, an older server. */
  status: ReactNode;
  /** The walk is read again: Follow and Back to the walk wait for the graph it lands. */
  disabled: boolean;
  onFollow: (relation: string, direction: ClosureDirection) => void;
  onBack: () => void;
}

export function FollowRelation({
  identity,
  seed,
  following,
  drawn,
  status,
  disabled,
  onFollow,
  onBack,
}: FollowRelationProps) {
  const [relations, setRelations] = useState<string[] | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [relation, setRelation] = useState("");
  const [direction, setDirection] = useState<ClosureDirection>("out");
  useAbortableEffect(
    async (signal, live) => {
      setRelations(null);
      setFailed(null);
      try {
        const names = await transitiveRelations(identity, { signal });
        if (live()) setRelations(names);
      } catch (e) {
        if (live()) setFailed(humanizeError(e, { read: true }));
      }
    },
    [identity.org, identity.namespace],
  );
  // The first relation is chosen until the person picks another the list still holds.
  useEffect(() => {
    if (relations && !relations.includes(relation)) setRelation(relations[0] ?? "");
  }, [relations, relation]);

  return (
    <section aria-labelledby="graph-follow-heading" className="flex flex-col gap-1 text-xs">
      <div className="flex flex-wrap items-end gap-2">
        <h2 id="graph-follow-heading" className="section-label text-text-muted self-center">
          Follow one relation
        </h2>
        {failed !== null ? (
          <span className="text-danger self-center">{failed}</span>
        ) : relations === null ? (
          <Loading layout="inline" label="Loading the transitive relations" />
        ) : relations.length === 0 ? (
          <span className="self-center text-text-muted">
            {NONE_MARKED}{" "}
            <Link
              component="button"
              type="button"
              size="sm"
              onClick={() => useStore.getState().navigate("setup", { query: { tab: "structure" } })}
            >
              Open Structure
            </Link>
          </span>
        ) : (
          <>
            <Select id="graph-follow-relation" label="Relation" value={relation} onSelect={setRelation}>
              {relations.map((r) => (
                <Select.Item key={r} value={r}>
                  {r}
                </Select.Item>
              ))}
            </Select>
            <Select
              id="graph-follow-direction"
              label="Direction"
              value={direction}
              onSelect={(v) => setDirection(v === "in" ? "in" : "out")}
            >
              {(["out", "in"] as const).map((d) => (
                <Select.Item key={d} value={d}>
                  <span className="inline-flex items-center gap-1">
                    {/* The option says what it lists; the arrow only draws the direction. */}
                    <Icon name={d === "in" ? "arrow-left" : "arrow-right"} size="xs" aria-hidden="true" />
                    {d === "out" ? `What ${seed} reaches` : `What reaches ${seed}`}
                  </span>
                </Select.Item>
              ))}
            </Select>
            <BusyButton
              id="graph-follow"
              type="secondary"
              htmlType="button"
              busy={following !== null}
              disabled={!relation || disabled}
              onClick={() => onFollow(relation, direction)}
            >
              {following !== null ? `Following ${following}…` : "Follow"}
            </BusyButton>
          </>
        )}
        {drawn && (
          <Button type="empty" htmlType="button" iconLeft="arrow-left" disabled={disabled} onClick={onBack}>
            Back to the walk
          </Button>
        )}
      </div>
      <p className="m-0 text-text-muted">{FOLLOW_HELP}</p>
      <p role="status" className="m-0 empty:hidden">
        {status}
      </p>
    </section>
  );
}

/** The line under a closure the node limit stopped, with the command that reads more. */
export function StoppedLine({ reached, command }: { reached: number; command: string }) {
  return (
    <>
      Stopped at {reached} nodes. To read more, run <code className="font-mono">{command}</code> (up to {NODES_MAX}).
    </>
  );
}
