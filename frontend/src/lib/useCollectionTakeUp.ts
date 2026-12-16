import { useCallback, useMemo, useRef, useState } from "react";
import { markNamespaceSeen } from "../api";
import { invalidateSharedCollections } from "./collectionPlaces";

/** Marks a visit that is still being sent. */
const SENDING = Symbol("sending");

/** One take-up from the page: its org, and the list answer on screen when its visit was
 *  recorded (`SENDING` until then). */
interface Visit {
  org: string;
  answer: unknown;
}

/** Collections taken up from this page (a visit, `namespace.mark_seen`), which read as taken
 *  up from the click until a list answer read after the visit replaces `listed`: the list
 *  then says it. A visit that failed takes nothing up, and another org starts with none.
 *  `listed`: the page's last `collection.list` answer, a new value for each answer. */
export function useCollectionTakeUp(
  org: string,
  listed: unknown,
): { takenUp: ReadonlySet<string>; takeUp: (namespace: string) => Promise<void> } {
  const [visits, setVisits] = useState<ReadonlyMap<string, Visit>>(() => new Map());
  // The answer on screen now: `takeUp` reads it after its await, when the `listed` of the
  // render that made it may be an older one.
  const shown = useRef(listed);
  shown.current = listed;
  const takenUp = useMemo(
    () =>
      new Set(
        [...visits]
          .filter(([, v]) => v.org === org && (v.answer === SENDING || v.answer === listed))
          .map(([namespace]) => namespace),
      ),
    [visits, org, listed],
  );
  const takeUp = useCallback(
    async (namespace: string) => {
      const record = (visit: Visit | null) =>
        setVisits((held) => {
          const next = new Map(held);
          if (visit) next.set(namespace, visit);
          else next.delete(namespace);
          return next;
        });
      record({ org, answer: SENDING });
      try {
        await markNamespaceSeen(org, namespace);
      } catch (e) {
        record(null);
        throw e;
      }
      record({ org, answer: shown.current });
      invalidateSharedCollections();
    },
    [org],
  );
  return { takenUp, takeUp };
}
