import { Button } from "@clickhouse/click-ui/Button";
import type { TextOwner } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import { displayLink } from "../../lib/displayLink";
import { Unavailable } from "../ui";
import { ExternalLink } from "../ui/ExternalLink";

export interface TextOwnerLinkProps {
  owner: TextOwner | null | undefined;
  /** A file's Re-upload flow; unset where the view cannot upload. */
  onUpload?: () => void;
  /** Loom-owned text: the Replace dialog prefilled with the current text; unset where the
   *  view cannot replace. */
  onReplace?: () => void;
  /** Why the caller cannot write the document, for the two flows above. */
  writeReason?: string | null;
  /** The words in place of "Fix in …" (Update or remove the anchor). */
  label?: string;
}

/** Where the document's text is changed: the repository file, the source page, a new
 *  revision of the uploaded file, or, for text Loom owns, a Replace of it. */
export function TextOwnerLink({ owner, onUpload, onReplace, writeReason = null, label }: TextOwnerLinkProps) {
  if (!owner) return null;
  if (owner.kind === "repository" || owner.kind === "source") {
    // Only a link that passes the server's display rule becomes an `href`.
    const link = displayLink(owner.kind === "repository" ? owner.link : owner.source_link);
    if (!link) return null;
    const text =
      label ??
      (owner.kind === "repository"
        ? docsText("ui.callout.fix_repository", { repo: owner.repo_name ?? "", repo_path: owner.repo_path ?? "" })
        : docsText("ui.callout.fix_source", { source_name: owner.source_name || link }));
    return (
      <ExternalLink href={link} size="sm">
        {text}
      </ExternalLink>
    );
  }
  const action = owner.kind === "file" ? onUpload : onReplace;
  if (!action) return null;
  const text = label ?? docsText(owner.kind === "file" ? "ui.callout.upload" : "ui.callout.replace");
  return (
    <Unavailable reason={writeReason}>
      <Button type="secondary" htmlType="button" onClick={action}>
        {text}
      </Button>
    </Unavailable>
  );
}
