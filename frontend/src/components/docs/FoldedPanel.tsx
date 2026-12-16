import { type ReactNode, useId, useState } from "react";
import { useFold } from "../../lib/folds";
import { SectionHeading } from "../ui/SectionHeading";

/** A document-view panel folded until a person opens it, as the browser remembers it. Its
 *  body mounts on the first open, so its read is made only then, and stays mounted after. */
export function FoldedPanel({ name, label, children }: { name: string; label: string; children: () => ReactNode }) {
  const [open, toggle] = useFold(name);
  const [opened, setOpened] = useState(open);
  const heading = useId();
  const body = useId();
  return (
    <section aria-labelledby={heading} className="border-t border-border pt-2">
      <SectionHeading
        id={heading}
        level={3}
        label={label}
        fold={{
          open,
          onToggle: () => {
            setOpened(true);
            toggle();
          },
          controls: body,
        }}
      />
      <div id={body} hidden={!open} className="pb-3">
        {opened && children()}
      </div>
    </section>
  );
}
