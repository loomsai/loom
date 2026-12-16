import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  answerQuestion,
  QUESTION_NOTE_MAX,
  QUESTION_TEXT_MAX,
  type Caller,
  type QuestionAnswerOutput,
  type TaskRow,
} from "../api/tasks";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { isOpAbsentNotMissing } from "../lib/opAbsent";
import { notReusedNote, reuseNote, type QuestionBrief } from "../lib/questions";
import { Alert, ChoiceGroup, fieldError, Unavailable } from "../components/ui";
import { toast } from "../components/Toast";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

const OTHER = "other";
const TEXT_ID = "question-answer-text";
const TEXT_ERROR_ID = "question-answer-text-error";
const NOTE_HINT_ID = "question-answer-note-hint";

/** What a refused answer says: the question moved on, or the server cannot answer yet. */
function refusal(e: unknown): { text: string; stale: boolean } {
  if (e instanceof ApiError && e.code === "QUESTION_ANSWERED")
    return { text: "Someone answered this question already.", stale: true };
  if (e instanceof ApiError && e.code === "QUESTION_DISMISSED")
    return { text: "This question was dismissed.", stale: true };
  if (e instanceof ApiError && e.code === "RESOURCE_NOT_FOUND")
    return { text: "No question you can read has this id.", stale: false };
  if (isOpAbsentNotMissing(e))
    return { text: "Answering needs a newer server. Try again after the upgrade.", stale: false };
  return { text: humanizeError(e), stale: false };
}

/**
 * Answers a question: one of its options, its recommendation, or the person's own words.
 * The body repeats what the panel behind shows, which a phone's dialog covers. The choice
 * starts on the recommendation, and the one submit button says what it sends. Mounted
 * only while open, behind `lazy()`.
 */
export function QuestionAnswerDialog({
  open,
  onOpenChange,
  identity,
  task,
  brief,
  subject,
  reason,
  onAnswered,
  onStale,
  onCloseAutoFocus,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  identity: Caller;
  task: TaskRow;
  brief: QuestionBrief;
  subject: string;
  /** Why the caller's role cannot answer, or null. */
  reason: string | null;
  onAnswered: (out: QuestionAnswerOutput) => void;
  /** The question was answered or dismissed elsewhere meanwhile: the list reads again. */
  onStale?: () => void;
  /** Where the focus goes as the dialog closes; without it, back to the control that opened it. */
  onCloseAutoFocus?: (e: Event) => void;
}) {
  const recommended = brief.options.find((o) => o.id === brief.recommended);
  const [choice, setChoice] = useState<string>(recommended?.id ?? brief.options[0]?.id ?? OTHER);
  const [text, setText] = useState("");
  const [note, setNote] = useState("");
  const [textError, setTextError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const accepting = !!recommended && choice === recommended.id;
  const reuse = reuseNote(brief.addressedTo, subject);
  const chosenLabel = choice === OTHER ? "Other" : (brief.options.find((o) => o.id === choice)?.label ?? choice);

  const submit = async () => {
    if (busy || reason) return;
    const own = text.trim();
    if (choice === OTHER && !own) {
      setTextError("Write your answer, or pick one of the options.");
      document.getElementById(TEXT_ID)?.focus();
      return;
    }
    setBusy(true);
    setError(null);
    const n = note.trim();
    try {
      const out = await answerQuestion(identity, {
        question_id: task.task_id,
        choice: accepting ? "recommended" : choice,
        ...(choice === OTHER ? { text: own } : {}),
        ...(n ? { note: n } : {}),
      });
      toast(`Answered: ${out.answer?.label || chosenLabel}`, "ok");
      onOpenChange(false);
      onAnswered(out);
    } catch (e) {
      const said = refusal(e);
      setError(said.text);
      setBusy(false);
      if (said.stale) onStale?.();
    }
  };

  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      title="Answer a question"
      onCloseAutoFocus={onCloseAutoFocus}
      footer={
        <>
          <CancelButton />
          <Unavailable reason={reason}>
            <Button type="primary" htmlType="button" onClick={submit} loading={busy}>
              {accepting ? "Accept recommendation" : "Answer"}
            </Button>
          </Unavailable>
        </>
      }
    >
      <div className="space-y-1.5">
        <p className="m-0 text-sm font-medium text-text whitespace-pre-wrap break-words">{brief.question}</p>
        {brief.context && <p className="m-0 text-text-muted whitespace-pre-wrap break-words">{brief.context}</p>}
        {recommended && (
          <p className="m-0 text-text-muted break-words">
            Recommended: {recommended.label}.{brief.recommendedReason ? ` ${brief.recommendedReason}` : ""}
          </p>
        )}
      </div>
      <ChoiceGroup
        label="Your choice"
        value={choice}
        onChange={(v) => {
          setChoice(v);
          setTextError(null);
        }}
        options={[
          ...brief.options.map((o) => ({
            value: o.id,
            label: o.id === recommended?.id ? `${o.label} (recommended)` : o.label,
            hint: o.why || undefined,
          })),
          { value: OTHER, label: "Other" },
        ]}
      />
      {choice === OTHER && (
        <TextAreaField
          id={TEXT_ID}
          label="Your own answer"
          value={text}
          onChange={(v) => {
            setText(v.slice(0, QUESTION_TEXT_MAX));
            if (v.trim()) setTextError(null);
          }}
          rows={3}
          maxLength={QUESTION_TEXT_MAX}
          {...fieldError(TEXT_ERROR_ID, textError)}
        />
      )}
      <div>
        <TextAreaField
          id="question-answer-note"
          label="Note (optional)"
          value={note}
          onChange={(v) => setNote(v.slice(0, QUESTION_NOTE_MAX))}
          rows={2}
          maxLength={QUESTION_NOTE_MAX}
          aria-describedby={NOTE_HINT_ID}
        />
        <p id={NOTE_HINT_ID} className="mt-1 mb-0 text-xs text-text-muted">
          Kept with the decision as its reasoning.
        </p>
      </div>
      <Alert state="info" size="small" text={reuse ?? notReusedNote(brief.addressedTo)} />
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
