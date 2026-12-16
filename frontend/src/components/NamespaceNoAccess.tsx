import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { arriveAt } from "../lib/place";
import { useStore } from "../lib/state";
import { PageContainer } from "../layout/PageContainer";
import { EmptyState } from "./EmptyState";
import { PageHeader } from "./ui";

/** Keep namespace views unmounted until access is known, so they issue no reads. */
export function NamespaceNoAccess({ namespace }: { namespace: string }) {
  const identity = useStore((s) => s.identity);
  const unchecked = useStore((s) => s.myNamespaces === null);
  const pending = useStore((s) => !!s.myNamespaces?.some((m) => m.namespace === namespace && m.status === "pending"));
  const setIdentity = useStore((s) => s.setIdentity);
  const setView = useStore((s) => s.setView);
  const openNamespacePicker = useStore((s) => s.openNamespacePicker);
  const current = identity?.namespace ?? "";
  // Boot asked namespace.get for a platform admin's link, which found nothing live or refused
  // it (a restricted namespace that is not a repository).
  const refused = useStore((s) => s.reachRefused === namespace);
  const copy = unchecked
    ? { title: "Try again in a moment", why: "Loom could not read your memberships just now.", lead: "Until then you" }
    : pending
      ? {
          title: "Your request to join is waiting for approval",
          why: "It opens once one of its admins approves your request.",
          lead: "Until then you",
        }
      : refused
        ? {
            title: "Loom finds no namespace by this name that your role reaches",
            why: "Check the name. A restricted namespace other than a repository also needs a grant and a token that names it.",
            lead: "You",
          }
        : {
            title: "Your account cannot read this namespace",
            why: "Ask one of its admins for a grant, or join a public namespace from the namespace picker.",
            lead: "Until then you",
          };
  return (
    <PageContainer>
      <PageHeader title={unchecked ? `Couldn't check your access to ${namespace}` : `No access to ${namespace}`} />
      <EmptyState
        icon={unchecked ? "warning" : pending ? "clock" : "lock"}
        title={copy.title}
        description={current ? `${copy.why} ${copy.lead} can keep working in ${current}.` : copy.why}
        action={
          unchecked || (identity && current)
            ? undefined
            : { label: "Find public namespaces to join", onClick: () => setView("browse") }
        }
      >
        {(unchecked || (identity && current)) && (
          <div className="mt-6 flex flex-wrap justify-center gap-2">
            {unchecked && (
              <Button type="primary" htmlType="button" onClick={() => window.location.reload()}>
                Retry
              </Button>
            )}
            {identity && current && (
              <Button
                type={unchecked ? "secondary" : "primary"}
                htmlType="button"
                aria-label={`Continue in ${current}`}
                onClick={() => {
                  setIdentity(identity);
                  arriveAt();
                }}
              >
                Continue
              </Button>
            )}
          </div>
        )}
      </EmptyState>
      <p className="text-center text-sm text-text-muted">
        Or pick another namespace from the{" "}
        <Link component="button" type="button" onClick={() => openNamespacePicker(true)}>
          namespace picker
        </Link>{" "}
        in the header.
      </p>
    </PageContainer>
  );
}
