import { useEffect, useState } from "react";
import { urlParam, useStore } from "./state";

/** One query key of the address, read on every render, and the component drawn again when
 *  the address moves (a navigation, Back and Forward). A page whose open object is its
 *  address reads it here: a row opened on the page, Back and Forward, a reload and a
 *  copied link all show the same page. */
export function useUrlParam(key: string): string | null {
  const [, setMoves] = useState(0);
  useStore((s) => s.navSeq); // a navigation renders the page again
  useEffect(() => {
    const onPop = () => setMoves((n) => n + 1);
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
  return urlParam(key);
}
