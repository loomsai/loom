import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { TextOwnerLink } from "./TextOwnerLink";

describe("TextOwnerLink", () => {
  afterEach(cleanup);

  it("links to the repository file, with no axe violation", async () => {
    const owner = {
      kind: "repository" as const,
      repo_name: "acme/api",
      repo_path: "docs/setup.md",
      link: "https://git.example.com/acme/api/blob/main/docs/setup.md",
    };
    const { container } = render(<TextOwnerLink owner={owner} />);
    expect(screen.getByRole("link", { name: /Fix in acme\/api: docs\/setup\.md/ })).toHaveAttribute("href", owner.link);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("links to the source page, and draws no link the display rule refuses", () => {
    render(
      <TextOwnerLink owner={{ kind: "source", source_name: "Wiki", source_link: "https://wiki.example.com/p/1" }} />,
    );
    expect(screen.getByRole("link", { name: /Fix in Wiki/ })).toBeInTheDocument();
    cleanup();
    const { container } = render(<TextOwnerLink owner={{ kind: "source", source_link: "http://wiki.example.com" }} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("opens a file's upload, and Loom's text's Replace with the role it needs", async () => {
    const onUpload = vi.fn();
    render(<TextOwnerLink owner={{ kind: "file" }} onUpload={onUpload} />);
    await userEvent.click(screen.getByRole("button", { name: "Upload a new revision" }));
    expect(onUpload).toHaveBeenCalled();
    cleanup();
    const reason = "Needs writer on team. An admin of it can grant that.";
    render(<TextOwnerLink owner={{ kind: "loom" }} onReplace={() => {}} writeReason={reason} />);
    const replace = screen.getByRole("button", { name: "Replace…" });
    expect(replace).toHaveAttribute("aria-disabled", "true");
    expect(replace).toHaveAccessibleDescription(reason);
  });

  it("draws nothing where the view cannot change the text", () => {
    const { container } = render(<TextOwnerLink owner={{ kind: "loom" }} />);
    expect(container).toBeEmptyDOMElement();
  });
});
