import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import { useStore } from "../lib/state";
import { REWRITTEN_SINCE, REWRITTEN_SINCE_WHY } from "../lib/stewardship";
import { TipTarget } from "./ui";

/**
 * The mark of a document whose text was stored again after its last review under the
 * reviewed content hash, with a link to the document. It is drawn beside the state's badge,
 * never in its place: the review still stands. The link opens the document in the Library
 * under the header's namespace, or through `open` where the host holds the document itself.
 * `onOpen` runs after it, for a dialog that closes itself.
 */
export function RewrittenSinceMark({ uri, open, onOpen }: { uri: string; open?: () => void; onOpen?: () => void }) {
  const openDocument = useStore((s) => s.openDocument);
  return (
    <>
      <TipTarget tip={REWRITTEN_SINCE_WHY}>
        <Badge text={REWRITTEN_SINCE} state="info" size="sm" />
      </TipTarget>
      <Link
        component="button"
        type="button"
        size="sm"
        onClick={() => {
          if (open) open();
          else openDocument(uri);
          onOpen?.();
        }}
      >
        Open the document
      </Link>
    </>
  );
}
