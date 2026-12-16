// Apart from TextClamp.tsx: the header's namespace trigger measures its name with this, and
// the component loads with the views that draw it.
import { useLayoutEffect, useState } from "react";

/**
 * Whether `el`'s text overflows its box, measured and re-measured as the box resizes or
 * `content` changes. Pass the element through a state ref (`ref={setEl}`), so a remount
 * (a tooltip wrapped round it) measures the new element. With `null` it keeps the last
 * answer.
 */
export function useClamped(el: HTMLElement | null, content: string): boolean {
  const [clamped, setClamped] = useState(false);
  useLayoutEffect(() => {
    if (!el) return;
    const measure = () => setClamped(el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [el, content]);
  return clamped;
}
