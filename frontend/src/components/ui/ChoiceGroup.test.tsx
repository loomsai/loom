import { render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { ChoiceGroup } from "./ChoiceGroup";

type Size = "s" | "m" | "l";

function Harness({ onChange, unavailable }: { onChange?: (v: Size) => void; unavailable?: string }) {
  const [size, setSize] = useState<Size>("s");
  return (
    <ChoiceGroup
      label="Size"
      value={size}
      onChange={(v) => {
        setSize(v);
        onChange?.(v);
      }}
      options={[
        { value: "s", label: "Small", hint: "Fits a laptop." },
        { value: "m", label: "Medium" },
        { value: "l", label: "Large", hint: "Needs a desk.", unavailable },
      ]}
    />
  );
}

describe("ChoiceGroup", () => {
  it("names the group by its label and each radio by its label string", () => {
    render(<Harness />);
    expect(screen.getByRole("radiogroup", { name: "Size" })).toBeInTheDocument();
    expect(screen.getAllByRole("radio").map((r) => r.getAttribute("aria-label"))).toEqual(["Small", "Medium", "Large"]);
    expect(screen.getByRole("radio", { name: "Small" })).toBeChecked();
  });

  it("makes the hint the radio's description", () => {
    render(<Harness />);
    expect(screen.getByRole("radio", { name: "Small" })).toHaveAccessibleDescription("Fits a laptop.");
    expect(screen.getByRole("radio", { name: "Large" })).toHaveAccessibleDescription("Needs a desk.");
    expect(screen.getByRole("radio", { name: "Medium" })).not.toHaveAttribute("aria-describedby");
  });

  it("moves the choice with the arrow keys and reports the typed value", async () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("radio", { name: "Small" }));
    // Radix moves focus a tick after keydown and selects only while the key is held.
    const press = async (name: string) => {
      await user.keyboard("{ArrowDown>}");
      await waitFor(() => expect(screen.getByRole("radio", { name })).toBeChecked());
      await user.keyboard("{/ArrowDown}");
    };
    await press("Medium");
    expect(onChange).toHaveBeenLastCalledWith("m");
    await press("Large");
    expect(onChange).toHaveBeenLastCalledWith("l");
  });

  // Fails when an option that cannot be picked leaves the tab order, loses its reason, or
  // can still be picked by a click. styles.css draws Click UI's disabled radio from
  // `aria-disabled` on a radio Radix has not disabled (no `data-disabled`).
  it("keeps an unavailable option focusable, described by its reason, and never picks it", async () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} unavailable="Out of stock." />);
    const large = screen.getByRole("radio", { name: "Large" });
    expect(large).toHaveAttribute("aria-disabled", "true");
    expect(large).not.toHaveAttribute("data-disabled");
    expect(large).not.toBeDisabled();
    expect(large).toHaveAccessibleDescription("Out of stock.");
    expect(screen.queryByText("Needs a desk.")).toBeNull();
    await userEvent.setup().click(large);
    expect(large).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "Small" })).toBeChecked();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("passes axe, with an unavailable option too", async () => {
    const { container, unmount } = render(<Harness />);
    expect(await axeViolations(container)).toEqual([]);
    unmount();
    const unavailable = render(<Harness unavailable="Out of stock." />);
    expect(await axeViolations(unavailable.container)).toEqual([]);
  });
});
