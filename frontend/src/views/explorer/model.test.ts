import { describe, expect, it } from "vitest";
import {
  edgeSource,
  emptyFilters,
  fromTraverse,
  isProvenance,
  matchEntities,
  type Provenance,
  visibleNodes,
  type WalkModel,
  type XNode,
} from "./model";

const entities = ["clickhouse", "loom", "hosted clickhouse", "click", "merge tree", "clickpipes"].map((value, i) => ({
  value,
  count: 10 - i,
}));

describe("matchEntities", () => {
  it("ranks prefix matches before substring matches, each in taxonomy order", () => {
    expect(matchEntities(entities, "click", 10).map((e) => e.value)).toEqual([
      "clickhouse",
      "click",
      "clickpipes",
      "hosted clickhouse",
    ]);
  });

  it("keeps at most `cap` matches, prefix ones first", () => {
    expect(matchEntities(entities, "click", 2).map((e) => e.value)).toEqual(["clickhouse", "click"]);
  });

  it("an empty query or no match gives nothing", () => {
    expect(matchEntities(entities, "", 8)).toEqual([]);
    expect(matchEntities(entities, "zzz", 8)).toEqual([]);
  });
});

function walkWith(via_provenance: string): WalkModel {
  const node: XNode = {
    entity: "loom",
    hop: 1,
    via_co_occur: 0,
    via_relation: "uses",
    via_direction: "out",
    via_provenance,
    valid_from: "",
    valid_to: "",
    community_id: null,
    path: ["clickhouse", "loom"],
    parent: "clickhouse",
    origin: "walk",
  };
  return { seed: "clickhouse", seedCommunityId: null, nodes: new Map([[node.entity, node]]), truncated: false };
}

const extractedOnly = () => ({ ...emptyFilters(), provenance: new Set<Provenance>(["extracted"]) });

describe("provenance chips", () => {
  it("isProvenance accepts the three tiers and nothing else", () => {
    expect(["extracted", "inferred", "facet"].every(isProvenance)).toBe(true);
    expect(isProvenance("")).toBe(false);
    expect(isProvenance("asserted")).toBe(false);
  });

  it("an unknown provenance fails an active filter and passes an empty one", () => {
    const m = walkWith("asserted");
    expect(visibleNodes(m, extractedOnly(), new Set(), new Set()).nodes).toEqual([]);
    expect(visibleNodes(m, emptyFilters(), new Set(), new Set()).nodes.map((n) => n.entity)).toEqual(["loom"]);
  });

  it("a known provenance passes the filter that names it", () => {
    const visible = visibleNodes(walkWith("extracted"), extractedOnly(), new Set(), new Set());
    expect(visible.nodes.map((n) => n.entity)).toEqual(["loom"]);
  });
});

describe("a walk that leaves from two spellings of the seed", () => {
  it("draws a node whose stored chain starts at the other spelling", () => {
    const hop = (entity: string, path: string[]) => ({
      entity,
      hop: path.length - 1,
      cumulative_weight: 0,
      via_co_occur: 1,
      via_relation: "",
      via_direction: "",
      community_id: null,
      path,
    });
    const m = fromTraverse({
      seed: "mars",
      seed_community_id: null,
      nodes: [
        hop("planet", ["mars", "planet"]),
        hop("blemish", ["mar", "blemish"]),
        hop("skin", ["mar", "blemish", "skin"]),
      ],
    });
    expect(m.nodes.get("blemish")?.parent).toBe("mars");
    expect(m.nodes.get("blemish")?.path).toEqual(["mar", "blemish"]);
    expect(edgeSource(m.nodes.get("blemish") as XNode)).toBe("mar");
    expect(edgeSource(m.nodes.get("skin") as XNode)).toBe("blemish");
    expect(m.nodes.get("skin")?.parent).toBe("blemish");
    const drawn = visibleNodes(m, emptyFilters(), new Set(), new Set()).nodes.map((n) => n.entity);
    expect(drawn.sort()).toEqual(["blemish", "planet", "skin"]);
    // A pin keeps the node's ancestors, not the spelling its chain left from.
    m.nodes.set("mar", {
      ...(m.nodes.get("skin") as XNode),
      entity: "mar",
      via_provenance: "facet",
      parent: "blemish",
    });
    const pinned = visibleNodes(
      m,
      { ...emptyFilters(), provenance: new Set<Provenance>(["extracted"]) },
      new Set(),
      new Set(["blemish"]),
    );
    expect(pinned.nodes.map((n) => n.entity)).toEqual(["blemish"]);
  });
});
