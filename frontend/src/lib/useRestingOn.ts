import { useEffect, useState } from "react";
import { countRestingOn } from "./upstream";
import { useOpReason } from "./useOpReason";

type Counted = { n: number; atLeast: boolean };

/** How many memories rest on `keys`, read when the surface shows them, for a role that
 *  reads it and a namespace that may hold a watched edge. Null until a count above 0
 *  arrives: nothing waits on it, and nothing reads "0". */
export function useRestingOn(scope: { org: string; namespace: string }, keys: readonly string[]): Counted | null {
  const reason = useOpReason("memory.backlinks", scope.namespace);
  const asked = JSON.stringify([scope.org, scope.namespace, keys]);
  const [count, setCount] = useState<{ asked: string; counted: Counted } | null>(null);
  useEffect(() => {
    if (reason !== null || keys.length === 0) return;
    let live = true;
    countRestingOn(scope, [...keys])
      .then((counted) => {
        if (live && counted && counted.n > 0) setCount({ asked, counted });
      })
      .catch(() => {});
    return () => {
      live = false;
    };
    // `asked` names the scope and the keys.
  }, [asked, reason]);
  return count?.asked === asked ? count.counted : null;
}
