import { afterEach, describe, expect, it } from "vitest";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { ActorLabel, actorLabel } from "./ActorLabel";

describe("actorLabel", () => {
  it("names what closed the mark and the client a person used", () => {
    expect(actorLabel({ by: "human:dana", by_kind: "person", by_channel: "dashboard" })).toBe("dana (person)");
    expect(actorLabel({ by: "human:dana", by_kind: "person", by_channel: "cli" })).toBe("dana (person, via CLI)");
    expect(actorLabel({ by: "human:dana", by_kind: "person", by_channel: "cli_unattended" })).toBe(
      "dana (person, via CLI, unattended)",
    );
    expect(actorLabel({ by: "ci-bot", by_kind: "agent" })).toBe("ci-bot (agent)");
    expect(actorLabel({ by: "document_marks", by_kind: "worker" })).toBe("document_marks");
    expect(actorLabel({ by: "", by_kind: "" })).toBe("");
  });
});

describe("ActorLabel", () => {
  afterEach(cleanup);

  it("prints the label with no axe violation, and nothing for a close with no writer", async () => {
    const { container } = render(<ActorLabel close={{ by: "ci-bot", by_kind: "agent" }} />);
    expect(screen.getByText("ci-bot (agent)")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    const empty = render(<ActorLabel close={{ by: "", by_kind: "" }} />);
    expect(empty.container).toBeEmptyDOMElement();
  });
});
