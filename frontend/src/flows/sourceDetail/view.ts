import {
  accessRuleWords,
  detailsHidden,
  isAssignedSource,
  isWorkerSource,
  type AccessRuleWords,
  type KnowledgeSourceDetail,
  type PlaceNoun,
} from "../../lib/knowledgeSources";

const UNAVAILABLE = "Not available to you";
const WORKER = "Not shown for worker sources";
// The server withholds an owner's details too when it cannot verify their connection,
// grant or destination.
export const UNVERIFIED = "Your access to this source could not be verified";

/** What the server shows this caller of a source, which every section reads alike. */
export interface DetailView {
  /** A source worker's registration or an assigned source. */
  worker: boolean;
  /** Assigned to a worker subject: its details are answered to every reader of the place. */
  assigned: boolean;
  /** Its details are withheld from this caller. */
  hidden: boolean;
  /** What a withheld detail reads in its place. */
  unavailable: string;
  /** Who reads its copies, in words. */
  rule: AccessRuleWords;
}

/** The server shows a connected source's details only to its verified owner, a source
 *  worker's registration's to nobody, and an assigned source's to every reader of its
 *  namespace. A registration reads selected resources, live or from a copy. */
export function detailView(detail: KnowledgeSourceDetail, noun: PlaceNoun): DetailView {
  const worker = isWorkerSource(detail);
  const assigned = isAssignedSource(detail);
  return {
    worker,
    assigned,
    hidden: !assigned && (detailsHidden(detail) || worker),
    unavailable: worker ? WORKER : detail.owned_by_caller ? UNVERIFIED : UNAVAILABLE,
    rule: accessRuleWords(detail.access_rule, noun, worker && !assigned),
  };
}
