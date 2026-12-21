import type { ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { MORE_SHOWN, useShowMore } from "../../lib/useShowMore";

/** A long list drawn a step at a time (`useShowMore`). The last press removes the button,
 *  and the first row it added takes the focus. */
export function CutList<T>({
  items,
  keyOf,
  className,
  rowClassName,
  children,
}: {
  items: T[];
  keyOf: (item: T) => string;
  className?: string;
  rowClassName?: string;
  children: (item: T) => ReactNode;
}) {
  const more = useShowMore(items, MORE_SHOWN, {
    key: keyOf,
    rows: (ul) =>
      [...(ul?.querySelectorAll<HTMLLIElement>(":scope > li") ?? [])].map((li) => [li.dataset.key ?? "", li]),
  });
  return (
    <>
      <ul ref={more.list} className={className}>
        {more.shown.map((item) => (
          <li key={keyOf(item)} data-key={keyOf(item)} tabIndex={-1} className={rowClassName}>
            {children(item)}
          </li>
        ))}
      </ul>
      {more.moreLabel && (
        <Button type="secondary" htmlType="button" className="mt-1" onClick={more.showMore}>
          {more.moreLabel}
        </Button>
      )}
    </>
  );
}
