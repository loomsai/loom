import { docsText } from "../../lib/docsText";
import { FoldedPanel } from "./FoldedPanel";

function PropertyTable({ properties }: { properties: Record<string, string> }) {
  const rows = Object.entries(properties);
  return (
    <table className="native-table text-xs">
      <caption className="sr-only">{docsText("ui.links.properties")}</caption>
      <thead>
        <tr>
          <th scope="col">{docsText("ui.links.property")}</th>
          <th scope="col">{docsText("ui.links.value")}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(([key, value]) => (
          <tr key={key}>
            <th scope="row" className="align-top font-mono font-normal">
              {key}
            </th>
            <td className="break-words">{value}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** The frontmatter properties of the revision read, as `knowledge.get` serves them. A
 *  document without any, a copy of a source (null) and a server that serves none show no
 *  panel. */
export function PropertiesPanel({ properties }: { properties: Record<string, string> | null | undefined }) {
  if (!properties || Object.keys(properties).length === 0) return null;
  return (
    <FoldedPanel name="properties" label={docsText("ui.links.properties")}>
      {() => <PropertyTable properties={properties} />}
    </FoldedPanel>
  );
}
