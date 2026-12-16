import { Fragment } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";

/** A path's steps, top first, split by Click UI's chevron. The chevron is drawn for the eye
 *  alone, so a screen reader hears a slash between the steps. */
export function PathSteps({ steps }: { steps: readonly string[] }) {
  return steps.map((step, i) => (
    // A path's steps never reorder, and two may share a title.
    <Fragment key={i}>
      {i > 0 && (
        <>
          {" "}
          <Icon name="chevron-right" size="xs" aria-hidden="true" className="inline-flex align-middle" />
          <span className="sr-only">/</span>{" "}
        </>
      )}
      {step}
    </Fragment>
  ));
}
