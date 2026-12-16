import { useId, useRef } from "react";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { GatedItem, menuReasons } from "./GatedItem";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { focusGivenBack } from "../../lib/place";
import { IconButton } from "../IconButton";
import { MenuTrigger } from "./Menu";

export interface RowMenuItem {
  label: string;
  icon?: IconName;
  onSelect: () => void;
  /** A destructive action: Click UI's danger item. */
  danger?: boolean;
  disabled?: boolean;
  /** Why the caller cannot use it now (their role, or a state such as items still to
   *  re-read): the item stays listed, `aria-disabled` and described by this reason (said
   *  once below the items), and choosing it does nothing. Radix's own `disabled` would drop
   *  it from keyboard focus, so its reason would go unread. */
  reason?: string | null;
}

export interface RowMenuProps {
  /** The row's name, for the trigger's "Actions for <name>". */
  name: string;
  items: RowMenuItem[];
  /** -1 inside a grid row that is one tab stop (its keys reach the menu). */
  tabIndex?: number;
  /** Called as the menu opens: an item that needs a read before it is offered asks here. */
  onOpen?: () => void;
}

/**
 * RowMenu — a list row's "More" menu: every per-row action but the one
 * dominant inline one, in Click UI's Dropdown behind a `dots-vertical` IconButton named
 * "Actions for <name>". Always visible, never on hover only, at the row's far right after
 * the meta slot; it sits over the row's stretched open button. Keyboard and focus are
 * Radix's: Enter, Space or ArrowDown open it, the arrows move, Escape closes it and focus
 * returns to the trigger. An item that opens a dialog takes the focus there. The focus the
 * closing menu gives back opens no tooltip: the person just used the button, and the
 * tooltip would cover the control beside it.
 */
export function RowMenu({ name, items, tabIndex, onOpen }: RowMenuProps) {
  const label = `Actions for ${name}`;
  const prefix = useId();
  // Set while Radix gives the focus back (synchronously, in its own close handler, unless
  // the person clicked outside): the trigger's focus then skips the tooltip's open.
  const givingBack = useRef(false);
  const { idOf, lines } = menuReasons(
    items.map((i) => i.reason),
    prefix,
  );
  return (
    <Dropdown modal={false} onOpenChange={(open) => open && onOpen?.()}>
      <MenuTrigger>
        {/* The default 32 px size, as Click UI's Table row actions. */}
        <IconButton
          icon="dots-vertical"
          label={label}
          tooltip="More actions"
          tabIndex={tabIndex}
          className="list-row-control"
          onFocus={(event) => {
            // Radix's tooltip skips a focus marked as handled: the one the closing menu gives
            // back, and the one a closing dialog gives back when an item of the menu opened it.
            if (givingBack.current || focusGivenBack()) event.preventDefault();
          }}
        />
      </MenuTrigger>
      {/* Radix names the menu after its trigger; the label names it instead. */}
      <Dropdown.Content
        align="end"
        aria-label={label}
        aria-labelledby={undefined}
        onCloseAutoFocus={() => {
          givingBack.current = true;
          queueMicrotask(() => {
            givingBack.current = false;
          });
        }}
      >
        {items.map((item) => (
          <GatedItem
            key={item.label}
            danger={item.danger}
            disabled={item.disabled}
            reason={item.reason}
            describedBy={item.reason ? idOf(item.reason) : undefined}
            onSelect={item.onSelect}
          >
            {/* Not Dropdown.Item's `icon`: Click UI names that svg after the icon, so the
                item's spoken name would carry it. */}
            <span className="inline-flex items-center gap-2">
              {item.icon && <Icon name={item.icon} size="sm" aria-hidden="true" />}
              {item.label}
            </span>
          </GatedItem>
        ))}
        {lines}
      </Dropdown.Content>
    </Dropdown>
  );
}
