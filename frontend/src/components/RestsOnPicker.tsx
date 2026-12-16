import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import type { Identity } from "../api";
import { searchMemory } from "../api/search";
import { linkEdge } from "../api/upstream";
import { errorLine } from "../lib/errorWords";
import * as U from "../lib/upstream";
import { toast } from "./Toast";
import { Unavailable } from "./ui";

type Found = { state: "idle" } | { state: "read"; keys: string[] } | { state: "failed"; message: string };

/** Focus the first line of `key` in the drawer's Upstream changes section. */
function showLine(key: string) {
  for (const el of document.querySelectorAll<HTMLElement>("[data-upstream-line]"))
    if (el.dataset.upstreamLine === key) return el.focus();
}

/**
 * Rests on…: a writer finds a memory of the row's own namespace (edges are local to one) and
 * declares that the row rests on it (`memory.link depends_on`). A key it already rests on
 * cannot be picked: linking it again would settle its note on every row at the key. When
 * that key changed, the row points to its line in the Upstream changes section.
 */
export function RestsOnPicker({
  identity,
  memoryKey,
  restsOn,
  flagged,
  reason,
  onLinked,
}: {
  identity: Identity;
  memoryKey: string;
  /** The keys the row already rests on. */
  restsOn: string[];
  /** The keys it rests on by `depends_on` whose upstream changed. */
  flagged: string[];
  /** Why the caller cannot link (callReason), or null. */
  reason: string | null;
  onLinked: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [found, setFound] = useState<Found>({ state: "idle" });
  const q = query.trim();
  useEffect(() => {
    setFound({ state: "idle" });
    if (q.length < 2) return;
    const ctl = new AbortController();
    const wait = window.setTimeout(() => {
      searchMemory(identity, q, { top_k: 8, legs: ["memory"], bodies: "none", signal: ctl.signal })
        .then((r) =>
          setFound({
            state: "read",
            keys: [...new Set(r.results.map((h) => h.memory_key))].filter((k) => k !== memoryKey),
          }),
        )
        .catch((e: unknown) => {
          if (!ctl.signal.aborted) setFound({ state: "failed", message: errorLine(e, { read: true }) });
        });
    }, 200);
    return () => {
      window.clearTimeout(wait);
      ctl.abort();
    };
  }, [identity, memoryKey, q]);

  const pick = async (key: string) => {
    try {
      await linkEdge(identity.org, {
        namespace: identity.namespace,
        from_key: memoryKey,
        to_key: key,
        relation: "depends_on",
      });
      toast(U.nowRestsOn([key]), "ok");
      setOpen(false);
      setQuery("");
      onLinked();
    } catch (e) {
      toast(errorLine(e), "error");
    }
  };

  if (!open)
    return (
      <Unavailable reason={reason}>
        <Button type="secondary" htmlType="button" iconLeft="plus" onClick={() => setOpen(true)}>
          {U.RESTS_ON}
        </Button>
      </Unavailable>
    );
  return (
    <div className="space-y-2">
      <SearchField
        aria-label={U.RESTS_ON_LABEL}
        placeholder={U.RESTS_ON_LABEL}
        value={query}
        onChange={setQuery}
        autoFocus
      />
      {q.length < 2 ? (
        <p className="m-0 text-xs text-text-muted">{U.PICK_HINT}</p>
      ) : found.state === "failed" ? (
        <p className="m-0 text-xs text-danger">{found.message}</p>
      ) : found.state === "read" && found.keys.length === 0 ? (
        <p className="m-0 text-xs text-text-muted">{U.noMatch(q)}</p>
      ) : (
        found.state === "read" && (
          <ul className="m-0 list-none space-y-1 p-0">
            {found.keys.map((key) => (
              <li key={key} className="flex items-center gap-2 text-xs">
                <span className="min-w-0 flex-1 truncate font-mono" title={key}>
                  {key}
                </span>
                {restsOn.includes(key) ? (
                  <>
                    <span className="text-text-muted">{U.ALREADY}</span>
                    {flagged.includes(key) && (
                      <Link
                        component="button"
                        type="button"
                        size="sm"
                        aria-label={U.seeChangeName(key)}
                        onClick={() => showLine(key)}
                      >
                        {U.SEE_CHANGE}
                      </Link>
                    )}
                  </>
                ) : (
                  <Button
                    type="secondary"
                    htmlType="button"
                    aria-label={U.restOnName(key)}
                    onClick={() => void pick(key)}
                  >
                    {U.restOn(key)}
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )
      )}
      <Button type="secondary" htmlType="button" onClick={() => setOpen(false)}>
        Cancel
      </Button>
    </div>
  );
}
