import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { getNamespace, type CollectionEntry, type NamespaceInfo } from "../api";
import { invalidateSharedCollections } from "../lib/collectionPlaces";
import { collectionTitle } from "../lib/collections";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { oneOf } from "../lib/oneOf";
import { Loading } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { TabTrigger } from "../components/ui/TabTrigger";
import { SettingRows } from "./namespaceSettings/SettingRows";
import { NOTHING_TO_SET, SETTINGS_TAB_TITLE, tabsShown, type SettingsTab } from "./namespaceSettings/tabs";

/**
 * A shared collection's settings, for its admin, on the General, Answers, Governance and
 * Vector search tabs. General and Governance hold the `SETTING_FIELDS` rows, read through
 * `namespace.get` on the collection's namespace and saved through
 * `collection.settings_set`; Answers and Vector search say there is nothing to set yet. Its
 * budget, rules and regression suites keep their own entries in the collection's menu.
 */
export function CollectionSettingsDialog({
  org,
  collection,
  open,
  onOpenChange,
}: {
  org: string;
  collection: CollectionEntry;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  // Opened from the menu, which offers it to the collection's admin alone. A collection's
  // name is its namespace's.
  const subject = { kind: "collection", org, collection: collection.namespace, address: collection.namespace } as const;
  const tabs = tabsShown(subject, true);
  const [tab, setTab] = useState<SettingsTab>("general");
  // The collection's settings; an Error when the read failed or found no row.
  const [info, setInfo] = useState<NamespaceInfo | Error | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      const read = await getNamespace({ org, namespace: collection.namespace }, { signal }).catch(
        (e: unknown) => new Error(errorLine(e, { read: true })),
      );
      if (live()) setInfo(read ?? new Error("Loom found no settings for this collection."));
    },
    [org, collection.namespace],
  );

  // After a save: the dialog's settings, and every list of collections, read again.
  const reread = async () => {
    invalidateSharedCollections();
    const read = await getNamespace({ org, namespace: collection.namespace });
    if (read) setInfo(read);
    return read;
  };

  const body = (t: SettingsTab) => {
    if (t === "answers" || t === "vector_search")
      return <p className="m-0 text-sm text-text-muted">{NOTHING_TO_SET}</p>;
    if (info === null) return <Loading label="Loading collection settings" />;
    if (info instanceof Error)
      return <p className="m-0 text-sm text-danger">{`Couldn't load the collection's settings: ${info.message}`}</p>;
    return <SettingRows tab={t} subject={subject} info={info} admin locked={false} reread={reread} />;
  };

  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      title={`Settings · ${collectionTitle(collection)}`}
      className="w-full max-w-[600px]"
    >
      <Tabs value={tab} onValueChange={(v) => setTab(oneOf(tabs, v) ?? "general")}>
        <Tabs.TriggersList className="mb-4" aria-label="Settings">
          {tabs.map((t) => (
            <TabTrigger key={t} value={t}>
              {SETTINGS_TAB_TITLE[t]}
            </TabTrigger>
          ))}
        </Tabs.TriggersList>
        {/* Every tab stays mounted, the inactive ones hidden: a tab switch keeps its drafts. */}
        {tabs.map((t) => (
          <Tabs.Content key={t} value={t} forceMount className="data-[state=inactive]:hidden">
            {body(t)}
          </Tabs.Content>
        ))}
      </Tabs>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onOpenChange(false)}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}
