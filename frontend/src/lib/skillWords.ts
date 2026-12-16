// The words of the Skills page's note field, its evidence row, the marks on a named
// operation and the Fetches tab's time window.
import { SKILL_EVIDENCE_MAX, SKILL_NOTE_MAX } from "../api/skills";

export const NOTE_LABEL = "Note (optional)";
export const NOTE_ON_SAVE = "What this revision changes and why. Reviewers read it in History.";
export const NOTE_ON_FORK = "What the fork is for.";
export const NOTE_ON_ARCHIVE = "Why the skill is archived.";
/** Under the field of a note that is too long. */
export const NOTE_TOO_LONG = `At most ${SKILL_NOTE_MAX} characters.`;
/** Why the dialog's send control is unavailable while the note is too long. */
export const NOTE_OVER = `The note is over ${SKILL_NOTE_MAX} characters.`;

export const CITE_OPEN = "Cite a run or a memory…";
export const CITE_KIND = "Cite";
export const CITE_ADD = "Add";
export const CITE_REMOVE = "Remove";
export const CITE_ALREADY = "This draft already cites it.";
export const CITE_FULL = `A draft cites at most ${SKILL_EVIDENCE_MAX} entries.`;
export const CITE_UNADDED = "Add the id you typed, or clear it.";

/** A kind's word inside a sentence: `kind` is the word a list draws it by ("Run"). */
const inSentence = (kind: string) => kind.toLowerCase();

/** The id field's label: "Run id". */
export const citeIdLabel = (kind: string) => `${kind} id`;
/** The id field's helper, which names the namespace an added entry is in. */
export const citeIdHelp = (kind: string, namespace: string) => `The id of a ${inSentence(kind)} in ${namespace}.`;
/** The name of an added entry's Remove button. */
export const citeRemoveLabel = (kind: string, id: string) => `${CITE_REMOVE} ${inSentence(kind)} ${id}`;
/** Said once an entry is added. */
export const citedLine = (kind: string, id: string) => `Cited ${inSentence(kind)} ${id}.`;
/** Under an added entry the server refused: the entry is in the namespace the person
 *  writes, so the refusal means no such row exists. */
export const citeRefused = (kind: string) =>
  `No ${inSentence(kind)} with this id in this namespace. Nothing was saved.`;

/** The least role a call of an operation needs, from the server's name: `ORG_ADMIN` reads
 *  "needs org admin". */
export const roleNeeded = (role: string) => `needs ${role.toLowerCase().replaceAll("_", " ")}`;
export const NOT_OVER_MCP = "Not served over MCP";
/** Before the names of the toolsets that list an operation. */
export const IN_TOOLSETS = "in toolsets: ";
/** The Decision section's line for the named operations MCP does not serve. */
export const notOverMcpLine = (n: number) =>
  `${n === 1 ? "1 named operation is not served over MCP." : `${n} named operations are not served over MCP.`} See the Checks tab.`;

export const TIME_WINDOW = "Time window";
/** A window's option: "7 days". */
export const windowLabel = (days: number) => `${days} days`;
