/**
 * A namespace admin's declared upstream rate for a source Loom reads with its own client,
 * opened from the source's row. It reads the stored rate through inspect as it opens and
 * saves it in a call of its own, keeping the stored per-class rates; clearing both fields
 * clears the rate. A server that answers inspect without `rate_budget` takes none, and the
 * dialog says so. Loaded on first use, behind `lazy()`.
 */
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { inspectKnowledgeSource, updateKnowledgeSource } from "../api/knowledgeSources";
import { fieldError, Loading } from "../components/ui";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { burstLong, burstMax, RATE_WORDS, rpsOf, type KnowledgeSourceRateBudget } from "../lib/knowledgeSources";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

const BURST_WRONG = "A burst from 1 to 10,000.";
// A burst shapes a declared rate: alone it limits no request, and the server refuses it.
const BURST_ALONE = "A burst goes with a declared rate.";
const NOT_SERVED = "This server does not take a declared rate for this source.";

type Read =
  | { kind: "loading" }
  | { kind: "ready"; stored: KnowledgeSourceRateBudget | null }
  | { kind: "failed"; error: string };

/** What is wrong with a burst beside the `rates` it shapes; "" when nothing is, or when
 *  `rates` is null: the rate field is wrong, and the burst is judged once it is right. */
function burstProblem(burst: number | null, rates: readonly number[] | null): string {
  if (Number.isNaN(burst)) return BURST_WRONG;
  if (burst === null || rates === null) return "";
  const cap = burstMax(rates);
  if (!cap) return BURST_ALONE;
  return burst > cap ? burstLong(cap) : "";
}

/** The field text of a stored value; "" for none. */
const shown = (n: number | null | undefined) => (n == null ? "" : String(n));

export function RateBudgetDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  onSaved,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  name: string;
  onSaved: () => void;
}) {
  const mounted = useMounted();
  const rateError = useId();
  const rateHint = useId();
  const burstError = useId();
  const [read, setRead] = useState<Read>({ kind: "loading" });
  const [rate, setRate] = useState("");
  const [burst, setBurst] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useAbortableEffect(
    async (signal, live) => {
      if (!open) return;
      try {
        const got = await inspectKnowledgeSource({ org, namespace }, name, { signal });
        if (!live()) return;
        const stored = got.rate_budget ?? null;
        setRate(shown(stored?.declared_rps));
        setBurst(shown(stored?.burst));
        setRead({ kind: "ready", stored });
      } catch (e) {
        if (live()) setRead({ kind: "failed", error: humanizeError(e, { read: true }) });
      }
    },
    [open, org, namespace, name],
  );
  const stored = read.kind === "ready" ? read.stored : null;
  const declared = rpsOf(rate);
  const bursts = rpsOf(burst, 1);
  const perClass = !!stored && Object.keys(stored.classes).length > 0;
  const rateWrong = Number.isNaN(declared) ? RATE_WORDS.wrong : "";
  // The rates the burst shapes, the declared one and the stored per-class ones; none
  // while the rate field holds no rate.
  const rates = rateWrong ? null : [...(declared === null ? [] : [declared]), ...Object.values(stored?.classes ?? {})];
  const burstWrong = burstProblem(bursts, rates);
  const changed = !!stored && (declared !== stored.declared_rps || bursts !== stored.burst);
  const savable = changed && !rateWrong && !burstWrong && !busy;

  const save = async () => {
    if (!stored || !savable) return;
    const classes = perClass ? { classes: stored.classes } : {};
    const budget = {
      ...(declared !== null ? { declared_rps: declared } : {}),
      ...(bursts !== null ? { burst: bursts } : {}),
      ...classes,
    };
    setBusy(true);
    setError("");
    try {
      await updateKnowledgeSource({ org, namespace }, name, { rate_budget: budget });
      if (!mounted.current) return;
      onSaved();
      onOpenChange(false);
    } catch (e) {
      if (mounted.current) setError(humanizeError(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <DialogFrame
      open={open}
      onOpenChange={(v) => {
        if (!busy) onOpenChange(v);
      }}
      width={460}
      title={`Upstream rate · ${name}`}
      description="Every server of this deployment sends the source's requests no faster than the rate declared here."
      footer={
        <>
          <CancelButton disabled={busy} />
          <Button type="primary" htmlType="button" loading={busy} disabled={!savable} onClick={() => void save()}>
            Save
          </Button>
        </>
      }
    >
      {read.kind === "loading" && <Loading label="Loading the declared rate" />}
      {read.kind === "failed" && <ErrorNote>{read.error}</ErrorNote>}
      {read.kind === "ready" && !stored && <p className="text-sm">{NOT_SERVED}</p>}
      {stored && (
        <>
          <div>
            <NumberField
              label={RATE_WORDS.label}
              value={rate}
              onChange={(value: string) => setRate(value)}
              disabled={busy}
              {...fieldError(rateError, rateWrong)}
              aria-describedby={rateWrong ? `${rateError} ${rateHint}` : rateHint}
            />
            <p id={rateHint} className="mt-1 text-xs text-text-muted">
              {RATE_WORDS.hint}
            </p>
          </div>
          <NumberField
            label="Burst"
            value={burst}
            onChange={(value: string) => setBurst(value)}
            disabled={busy}
            {...fieldError(burstError, burstWrong)}
          />
          {perClass && (
            <p className="text-xs text-text-muted">
              Rates per method class stay as stored:{" "}
              {Object.entries(stored.classes)
                .map(([c, rps]) => `${c} ${rps}`)
                .join(", ")}
              .
            </p>
          )}
          {error && <ErrorNote>{error}</ErrorNote>}
        </>
      )}
    </DialogFrame>
  );
}
