import { describe, expect, it } from "vitest";
import { type CuratorOpinion, opinionsByProposal } from "./curator";

const opinion = (memory_id: string, over: Partial<CuratorOpinion> = {}): CuratorOpinion => ({
  memory_id,
  verdict: { code: "fits", title: "Fits, the server says" },
  reason: { code: "in_scope", title: "The guide covers it" },
  ...over,
});

describe("opinionsByProposal", () => {
  // Fails when a served verdict is lost or read as withheld.
  it("answers the served opinion for its proposal", () => {
    const served = opinion("m1");
    const by = opinionsByProposal({ opinions: { items: [served], withheld: [] } });
    expect([...by]).toEqual([["m1", { served }]]);
  });

  // Fails when a withheld entry is dropped, so its proposal reads as never asked about, or
  // when its words are replaced by ones the page holds.
  it("answers the withheld entry with the server's words", () => {
    const withheld = { memory_id: "m2", reason: "proposal_changed", title: "Text changed, the server says" };
    const by = opinionsByProposal({ opinions: { items: [opinion("m1")], withheld: [withheld] } });
    expect(by.get("m2")).toEqual({ withheld });
    expect(by.get("m1")).toEqual({ served: opinion("m1") });
    expect(by.get("m3")).toBeUndefined();
  });

  // A server one release behind serves an opinion given under an earlier revision of the
  // guide in `items`. Fails when its verdict reaches the page.
  it("reads an earlier-guide item as withheld for the guide", () => {
    const by = opinionsByProposal({ opinions: { items: [opinion("m1", { earlier_guide: true })] } });
    expect(by.get("m1")).toEqual({
      withheld: { memory_id: "m1", reason: "evidence_changed", title: "Guide changed since opinion" },
    });
  });

  // Fails when an answer of a server that sends no `withheld` list, or no section, throws.
  it("reads an answer with no withheld list as one that withholds nothing", () => {
    const by = opinionsByProposal({ opinions: { items: [opinion("m1", { earlier_guide: false })] } });
    expect([...by.keys()]).toEqual(["m1"]);
    expect(by.get("m1")).toHaveProperty("served");
    expect(opinionsByProposal({}).size).toBe(0);
    expect(opinionsByProposal({ opinions: null }).size).toBe(0);
  });
});
