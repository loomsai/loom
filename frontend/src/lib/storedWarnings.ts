/** What a document's text was stored with but Loom could not track, link or serve as
 *  properties, in words: the answer of a text write, and the Covers panel's anchor
 *  warnings. */
import type { AnchorWarningOut, KnowledgeAddResponse } from "../api/knowledge";
import { docsText } from "./docsText";

/** An anchor warning in words: the server's sentence, else its code and declaration. */
export const anchorWarningLine = (w: AnchorWarningOut) => w.text || [w.code, w.declared].filter(Boolean).join(": ");

/** A text write's warnings, one line per kind: the anchor, link and decision warnings as
 *  served, the skipped properties as `key: why`. */
export function storedWarnings(
  r: Pick<KnowledgeAddResponse, "anchor_warnings" | "link_warnings" | "decision_warnings" | "properties_skipped">,
): string[] {
  const anchors = (r.anchor_warnings ?? []).map(anchorWarningLine);
  const links = (r.link_warnings ?? []).map((w) => w.message);
  const decisions = (r.decision_warnings ?? []).map((w) => w.message);
  const skipped = r.properties_skipped ?? [];
  return [
    ...(anchors.length ? [docsText("ui.write.anchor_warnings", { warnings: anchors.join("; ") })] : []),
    ...(links.length ? [links.join(" ")] : []),
    ...(decisions.length ? [decisions.join(" ")] : []),
    ...(skipped.length ? [docsText("ui.links.properties_skipped", { skipped: skipped.join("; ") })] : []),
  ];
}
