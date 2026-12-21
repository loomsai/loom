import { useStore } from "../lib/state";
import { PageContainer } from "../layout/PageContainer";
import { EmptyState } from "./EmptyState";
import { PageHeader } from "./ui";

/** The page for an address no page of the dashboard answers. The address itself is not
 *  printed: the page never shows text a link made up. The default export, so its lazy
 *  import in App.tsx needs no wrapper in the boot chunk. */
export default function PageNotFound() {
  const setView = useStore((s) => s.setView);
  return (
    <PageContainer>
      <PageHeader title="Page not found" />
      <EmptyState
        icon="search"
        title="No page of the dashboard is at this address"
        description="It may be mistyped, or come from a link to a page that has moved."
        action={{ label: "Open Memories", onClick: () => setView("memories") }}
      />
    </PageContainer>
  );
}
