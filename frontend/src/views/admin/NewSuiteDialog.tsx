// The New suite dialog: a name, what the suite covers and its first case, published as
// the suite's first revision. More cases are added on the suite's page.
import { useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { documentsIgnored, publishSuite, type SuiteCase } from "../../api/suites";
import { Alert, fieldError } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { errorLine } from "../../lib/errorWords";
import { isOpAbsent } from "../../lib/opAbsent";
import { caseErrors, documentProblem, sameCase, sameOrigin, SUITE_NAME } from "../../lib/suiteChanges";
import { useSuitesScope } from "../../lib/suitesPlace";
import { useLeaveGuard } from "../../lib/useLeaveGuard";
import { CaseFields, described, discardTyped, finished, NEW_CASE } from "./SuiteCaseForm";
import { SELECTION, SelectionField } from "./SuiteSelection";

/** What the page, and this dialog, say on a server that does not serve suites (a replica
 *  of the build before this one, during a rolling upgrade). */
export const NOT_SERVED = "Regression suites are not available on this deployment yet.";

const without = (names: string[], name: string) => names.filter((n) => n !== name);

export function NewSuiteDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  /** The suite exists: its name, the revision the server answered, and whether the server
   *  named a document list the dialog sent as ignored. */
  onCreated: (suite: string, revision: number, documentsIgnored: boolean) => void;
}) {
  const scope = useSuitesScope();
  const id = useId();
  const [name, setName] = useState("");
  const [keys, setKeys] = useState<string[]>([]);
  const [prefixes, setPrefixes] = useState<string[]>([]);
  const [documents, setDocuments] = useState<string[]>([]);
  const [documentPrefixes, setDocumentPrefixes] = useState<string[]>([]);
  const [first, setFirst] = useState<SuiteCase>(NEW_CASE);
  // Errors show from the first Create on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  // What the server answered in place of a new suite: the name is taken, or its refusal.
  const [refusal, setRefusal] = useState<string | null>(null);

  const suite = name.trim();
  const firstCase = finished(first);
  const errors = caseErrors(firstCase, []);
  const nameError = SUITE_NAME.test(suite) ? null : "Use lower-case letters, digits, _ . and -, at most 64 characters.";
  // A suite with no document goes out without the two document lists, as the request a
  // server a release behind expects.
  const selected = documents.length + documentPrefixes.length > 0;
  const suiteDocument = {
    memory_keys: keys,
    memory_key_prefixes: prefixes,
    ...(selected ? { source_uris: documents, source_uri_prefixes: documentPrefixes } : {}),
    cases: [firstCase],
  };
  const covered = keys.length + prefixes.length > 0 || selected;
  const coverError = covered
    ? documentProblem(suiteDocument)
    : "Add at least one memory key, key prefix or document address.";

  // Typed text is dropped only on a yes: by Escape, a click beside the dialog or Close,
  // and by leaving the page. Cancel says so itself.
  const typed =
    name !== "" ||
    covered ||
    first.case_id !== "" ||
    !sameCase(first, NEW_CASE) ||
    !sameOrigin(first.origin, NEW_CASE.origin);
  // Once the suite is created nothing typed is unsent: opening its page asks nothing.
  const created = useRef(false);
  const discard = () => (created.current ? Promise.resolve(true) : discardTyped("for the new suite"));
  useLeaveGuard(typed, discard);
  const dismiss = async () => {
    if (!busy && (!typed || (await discard()))) onClose();
  };

  const create = async () => {
    setChecked(true);
    if (busy || nameError || coverError || Object.keys(errors).length > 0) return;
    setBusy(true);
    setRefusal(null);
    try {
      const answer = await publishSuite(scope, suite, 0, suiteDocument);
      // A suite of this name with another document: nothing was written.
      if (answer.conflict) setRefusal(`A suite named ${suite} already exists in this namespace. Choose another name.`);
      else {
        created.current = true;
        onCreated(suite, answer.revision, documentsIgnored(answer));
      }
    } catch (e) {
      setRefusal(isOpAbsent(e) ? NOT_SERVED : `Couldn't create the suite: ${errorLine(e)}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open onOpenChange={(open) => !open && void dismiss()} title="New suite" className="w-full max-w-[640px]">
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void create();
        }}
      >
        <div>
          <TextField
            id={`${id}name`}
            label="Name"
            value={name}
            onChange={setName}
            placeholder="finance"
            {...described(`${id}name-hint`, fieldError(`${id}name-error`, checked && nameError))}
          />
          <p id={`${id}name-hint`} className="mt-1 text-xs text-text-muted">
            Lower-case letters, digits, _ . and -, at most 64 characters. The name cannot be changed.
          </p>
        </div>
        <div className="space-y-3">
          <SelectionField
            {...SELECTION.keys}
            names={keys}
            onAdd={(n) => setKeys((was) => [...without(was, n), n])}
            onRemove={(n) => setKeys((was) => without(was, n))}
          />
          <SelectionField
            {...SELECTION.prefixes}
            names={prefixes}
            onAdd={(n) => setPrefixes((was) => [...without(was, n), n])}
            onRemove={(n) => setPrefixes((was) => without(was, n))}
          />
          <SelectionField
            {...SELECTION.documents}
            names={documents}
            onAdd={(n) => setDocuments((was) => [...without(was, n), n])}
            onRemove={(n) => setDocuments((was) => without(was, n))}
          />
          <SelectionField
            {...SELECTION.documentPrefixes}
            names={documentPrefixes}
            onAdd={(n) => setDocumentPrefixes((was) => [...without(was, n), n])}
            onRemove={(n) => setDocumentPrefixes((was) => without(was, n))}
          />
          {checked && coverError && <Alert role="alert" state="danger" text={coverError} />}
        </div>
        <fieldset className="m-0 min-w-0 border-0 p-0">
          <legend className="mb-2 p-0 text-sm font-semibold">First case</legend>
          <CaseFields value={first} onChange={setFirst} errors={checked ? errors : {}} idFixed={false} />
        </fieldset>
        {refusal && <Alert role="alert" state="danger" text={refusal} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" loading={busy}>
            Create suite
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
