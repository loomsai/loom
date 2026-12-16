import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { BuiltFromPanel, type BuiltFromPanelProps } from "./BuiltFromPanel";
import { CoversPanel, type CoversPanelProps } from "./CoversPanel";
import { PropertiesPanel } from "./PropertiesPanel";
import { ReportsPanel } from "./ReportsPanel";
import { StaleHistory } from "./StaleHistory";

export type DocumentPanelsProps = CoversPanelProps &
  Pick<BuiltFromPanelProps, "derivedFrom" | "onOpen"> & {
    /** `knowledge.get`'s `properties`. */
    properties: Record<string, string> | null | undefined;
  };

/** The document view's living-documents panels: its open outdated reports, the code it
 *  covers, what it was built from and what was built from it, its stale history and its
 *  properties. One chunk, loaded when a document opens. */
export function DocumentPanels({ derivedFrom, onOpen, properties, ...props }: DocumentPanelsProps) {
  const { place, sourceUri } = props;
  // The reports op shows an administrator everyone's reports, anyone else their own.
  const admin = useNamespaceRoleRead(place.namespace).role === "admin";
  return (
    <>
      <ReportsPanel place={place} sourceUri={sourceUri} admin={admin} />
      <CoversPanel {...props} />
      <BuiltFromPanel place={place} sourceUri={sourceUri} derivedFrom={derivedFrom} onOpen={onOpen} />
      <StaleHistory place={place} sourceUri={sourceUri} />
      <PropertiesPanel properties={properties} />
    </>
  );
}
