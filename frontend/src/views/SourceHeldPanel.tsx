/**
 * A source's held values, for a namespace admin: read when the panel opens, 200 at a time
 * with Load more, each linked to its document and released or purged through
 * `HeldItemDialog`. A page that read its share of rows may hold none and still offer Load
 * more. An item leaves the list once its release or purge is answered; the list is not
 * read again.
 * Loaded on first use, behind `lazy()`.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { knowledgeSourceHeld } from "../api/knowledgeSources";
import { PageLink } from "../components/PageLink";
import { ListTime } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { HeldItemDialog } from "../flows/HeldItemDialog";
import { CancelButton, DialogFrame, ErrorNote } from "../flows/TaskDialogFrame";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import type { HeldItem } from "../lib/knowledgeSources";

export function SourceHeldPanel({
  org,
  namespace,
  name,
  onClose,
  onChanged,
}: {
  org: string;
  namespace: string;
  /** The source's name. */
  name: string;
  onClose: () => void;
  /** A value was released or purged: the source list reads its count again. */
  onChanged: () => void;
}) {
  const [items, setItems] = useState<HeldItem[] | null>(null);
  const [cursor, setCursor] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  const [acting, setActing] = useState<{ item: HeldItem; action: "release" | "purge" } | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const out = await knowledgeSourceHeld({ org, namespace }, name, {}, { signal });
        if (!live()) return;
        setItems(out.items);
        setCursor(out.next_cursor);
      } catch (e) {
        if (live()) setError(humanizeError(e));
      }
    },
    [org, namespace, name],
  );
  const loadMore = async () => {
    setMore(true);
    setError(null);
    try {
      const out = await knowledgeSourceHeld({ org, namespace }, name, { cursor });
      setItems((now) => [...(now ?? []), ...out.items]);
      setCursor(out.next_cursor);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setMore(false);
    }
  };
  return (
    <DialogFrame
      open
      width={720}
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title={`Held values of ${name}`}
      description="Credential-shaped values its documents hold aside. Release one into its text, or purge it for good."
      footer={<CancelButton label="Close" />}
    >
      {items === null && !error && <p className="text-sm text-text-muted">Loading…</p>}
      {items !== null && items.length === 0 && (
        <p className="text-sm text-text-muted">{cursor ? "None in the values read so far." : "No held values."}</p>
      )}
      {items !== null && items.length > 0 && (
        <ul className="space-y-3" aria-label={`Held values of ${name}`}>
          {items.map((item) => (
            <li key={item.item_id} className="space-y-1 text-sm" data-held={item.item_id}>
              <div className="flex flex-wrap items-center gap-x-2">
                <span className="min-w-0 break-words font-medium">
                  <PageLink view="knowledge" query={{ doc: item.source_uri }} namespace={namespace} mono={false}>
                    {item.title || item.source_uri}
                  </PageLink>
                </span>
                <span className="font-mono text-xs">{item.kind}</span>
                <span className="text-xs text-text-muted">
                  held <ListTime time={item.held_at} quiet />
                </span>
              </div>
              <p className="whitespace-pre-wrap break-words font-mono text-xs text-text-muted">{item.preview}</p>
              <div className="flex gap-2">
                <Button type="secondary" htmlType="button" onClick={() => setActing({ item, action: "release" })}>
                  Release
                </Button>
                <Button type="danger" htmlType="button" onClick={() => setActing({ item, action: "purge" })}>
                  Purge
                </Button>
              </div>
            </li>
          ))}
        </ul>
      )}
      {cursor && (
        <BusyButton type="secondary" htmlType="button" busy={more} onClick={() => void loadMore()}>
          Load more
        </BusyButton>
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
      {acting && (
        <HeldItemDialog
          org={org}
          namespace={namespace}
          name={name}
          item={acting.item}
          action={acting.action}
          onClose={() => setActing(null)}
          onDone={(out) => {
            setItems((now) => (now ?? []).filter((i) => i.item_id !== out.item_id));
            setActing(null);
            onChanged();
          }}
        />
      )}
    </DialogFrame>
  );
}
