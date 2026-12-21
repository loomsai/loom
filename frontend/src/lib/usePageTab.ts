import { useEffect, useState } from "react";
import { oneOf } from "./oneOf";
import { setViewParam } from "./state";
import { useUrlParam } from "./useUrlParam";

/** A page's open tab and the way to pick one, kept in the address's `tab`, so a reload, a
 *  copied link and Back show the same tab; picking `home` writes none. Other pages own
 *  `tab` too (Review queue, Settings, Health) and a navigation carries it here, so a value
 *  this page has no tab for is dropped from the address as the page opens. */
export function usePageTab<T extends string>(tabs: readonly T[], home: T): [T, (tab: T) => void] {
  const asked = useUrlParam("tab");
  const known = oneOf(tabs, asked);
  const [, setMoves] = useState(0);
  useEffect(() => {
    if (asked !== null && known === null) setViewParam("tab", null);
  }, [asked, known]);
  const pick = (tab: T) => {
    setViewParam("tab", tab === home ? null : tab);
    setMoves((n) => n + 1);
  };
  return [known ?? home, pick];
}
