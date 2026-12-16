// What the server's checks say of the revision shown. The operations are the names the
// server stored when the revision was saved, judged against the build that answers; the
// findings come from one check of the files the page read, asked when the tab opens.
import { useState } from "react";
import { checkSkill, revisionText, type SkillCheckResponse, type SkillDetail } from "../../api";
import { Alert, Loading } from "../../components/ui";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { useIdentity } from "../../lib/state";
import { Notes, Operations } from "./CheckFolder";
import { NotServed } from "./NotServed";

type Checked = { report: SkillCheckResponse } | { error: unknown };

/** `detail` is a read that answered every file's text. */
export function ChecksTab({ namespace, detail }: { namespace: string; detail: SkillDetail }) {
  const { org } = useIdentity();
  const [checked, setChecked] = useState<Checked | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      const { content, files } = revisionText(detail);
      const sent = [{ path: "SKILL.md", text: content }, ...files.map((f) => ({ path: f.path, text: f.text }))];
      try {
        const report = await checkSkill({ org, namespace }, sent, { signal });
        if (live()) setChecked({ report });
      } catch (e) {
        if (live()) setChecked({ error: e });
      }
    },
    [org, namespace, detail],
  );

  return (
    <div className="space-y-3">
      {/* The tab stands under the page's h2, with no "Checks" heading between. */}
      <Operations operations={detail.operations ?? []} level={3} />
      {checked === null && <Loading label="Checking the files" layout="inline" />}
      {/* A check that failed is an error, never a list with nothing in it. */}
      {checked &&
        "error" in checked &&
        (isOpAbsent(checked.error) ? (
          <NotServed />
        ) : (
          <Alert
            role="alert"
            state="danger"
            text={
              <>
                <strong>The files were not checked.</strong> {humanizeError(checked.error, { read: true })}
              </>
            }
          />
        ))}
      {checked && "report" in checked && (
        <Notes label="Worth a look" notes={checked.report.findings ?? []} none="Nothing to look at." level={3} />
      )}
    </div>
  );
}
