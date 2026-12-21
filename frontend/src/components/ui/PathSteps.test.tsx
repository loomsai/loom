import { describe, expect, it } from "vitest";
import { render } from "../../test/rtl";
import { PathSteps } from "./PathSteps";

describe("PathSteps", () => {
  it("splits the steps with Click UI's chevron, which a screen reader hears as a slash", () => {
    const { container } = render(
      <span>
        <PathSteps steps={["Documents", "Team", "Research"]} />
      </span>,
    );
    expect(container).toHaveTextContent("Documents / Team / Research");
    const chevrons = container.querySelectorAll("[aria-hidden='true'] svg, svg[aria-hidden='true']");
    expect(chevrons).toHaveLength(2);
    expect(container.textContent).not.toContain("›");
  });
});
