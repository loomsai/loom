// The Same text row of a proposal's review: the other keys under which a pending proposal
// holds the same stored text. The server compares stored hashes, so two wordings of one
// fact do not name each other.
import { Fragment } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import type { MemoryProposal } from "../../api";
import { MetaRow } from "../../components/ui/Meta";

/** The **Same text** row of a review: each other key is a link that opens its proposal
 *  through `onOpen`, and the keys past the ones listed are counted. A proposal no other
 *  key shares its text with, and an answer without the fields, draw no row. */
export function ProposalSameText({ proposal, onOpen }: { proposal: MemoryProposal; onOpen: (key: string) => void }) {
  const total = proposal.same_text_total ?? 0;
  if (total <= 0) return null;
  const keys = proposal.same_text_keys ?? [];
  const more = total - keys.length;
  return (
    <MetaRow label="Same text">
      Also proposed under{" "}
      {keys.map((key, at) => (
        <Fragment key={key}>
          {at > 0 && ", "}
          <Link
            component="button"
            type="button"
            size="sm"
            weight="mono"
            className="break-all text-left"
            onClick={() => onOpen(key)}
          >
            {key}
          </Link>
        </Fragment>
      ))}
      {more > 0 && ` and ${more.toLocaleString()} more`}
    </MetaRow>
  );
}
