import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { fieldError } from "../components/ui/fieldError";
import { prNumberOf } from "../lib/codeWords";

export const PR_NUMBER_PROBLEM = "Enter a pull request number: a whole number above 0.";

/** Go to PR: asks for a pull request's number and hands it on. The review brief drawer it
 *  opens says what there is of that pull request, so its states are worded in one place.
 *  Mounted per opening, so a number typed before does not come back. */
export function OpenPrDialog({ onShow, onClose }: { onShow: (pr: number) => void; onClose: () => void }) {
  const [text, setText] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const submit = () => {
    const pr = prNumberOf(text);
    if (!pr) {
      setProblem(PR_NUMBER_PROBLEM);
      return;
    }
    onShow(pr);
  };
  return (
    <Modal
      open
      onOpenChange={(open) => !open && onClose()}
      title="Show a pull request's brief"
      className="w-full max-w-[420px]"
    >
      {/* The field's own words say what a PR number is, not the browser's bubble. */}
      <form
        noValidate
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <NumberField
          id="open-pr-number"
          label="PR number"
          {...fieldError("open-pr-number-error", problem)}
          min={1}
          step={1}
          value={text}
          onChange={(value: string) => {
            setText(value);
            setProblem(null);
          }}
        />
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit">
            Show brief
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
