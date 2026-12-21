import { describe, expect, it } from "vitest";
import { PLANE_PAGES, planePage } from "./planes";
import { repositoryText } from "../../../test/opNames";

// Every plane mentor.brief reports (tests/unit/snapshots/mentor_planes.json, which the
// server's tests/unit/test_mentor_planes.py writes from mentor_rules.PLANES) is mapped to a
// page or explicitly to none: a plane the server adds fails here until it is mapped.
describe("the page each mentor plane links to", () => {
  it("maps every plane the server reports, and no other", async () => {
    const text = await repositoryText("tests", "unit/snapshots/mentor_planes.json");
    if (text === null) return; // a frontend-only checkout has no tests tree
    const { planes } = JSON.parse(text) as { planes: string[] };
    expect(Object.keys(PLANE_PAGES).sort()).toEqual([...planes].sort());
  });

  it("links an admin page only for a namespace admin, and nothing for a plane with no page", () => {
    expect(planePage("conflicts", false)).toBeNull();
    expect(planePage("conflicts", true)).toMatchObject({ view: "admin:review_queue", page: "Review queue" });
    expect(planePage("erasure", true)).toMatchObject({ view: "admin:legal_holds", query: { tab: "erasures" } });
    expect(planePage("erasure", false)).toBeNull();
    expect(planePage("tracker", false)).toMatchObject({ view: "code", arriveFocus: "trackers-heading" });
    expect(planePage("claims", false)).toMatchObject({ view: "memories", page: "Memories" });
    // Typed records live on Settings' Structure tab.
    expect(planePage("records", false)).toMatchObject({ view: "setup", query: { tab: "structure" } });
    // Skills and Tasks are pages every reader of the namespace opens.
    expect(planePage("skills", false)).toMatchObject({ view: "skills", page: "Skills" });
    expect(planePage("tasks", false)).toMatchObject({ view: "tasks", page: "Tasks" });
    expect(planePage("scratchpad", true)).toBeNull();
    expect(planePage("a later plane", true)).toBeNull();
    expect(planePage(null, true)).toBeNull();
  });
});
