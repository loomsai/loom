/**
 * Where an added document source's copies go, chosen in the Library's add dialog: the place
 * the dialog opened from, a collection the person writes, or one made from the dialog with
 * New collection. Loaded with the dialog.
 *
 * It owns the pick and its two reads: who can see the pick, which is the Library header's
 * read (`useAudience`, over its grants and each parent's), and whether the pick takes
 * sources. The dialog gets one `destination` and sends every call to it. Nothing here
 * authorizes: the server authorizes each call on the place it names.
 */
import { type CSSProperties, useEffect, useId, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import type { CollectionCreated, CollectionEntry } from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { CollectionsListNote } from "../components/ui/CollectionsListNote";
import { Loading } from "../components/ui/Loading";
import { CREATE_COLLECTION_PARENT_ID, CreateCollectionDialog } from "../flows/CreateCollectionDialog";
import { AddSourceDialog, type AudienceConfirmed, type SourceDestination } from "../flows/KnowledgeSourceDialog";
import { ErrorNote } from "../flows/TaskDialogFrame";
import { canHold, collectionsListState, distinctTitle, namespaceLabel, repeatedTitles } from "../lib/collections";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { mySpellings, namesMe } from "../lib/grantSubject";
import { useAbortableEffect } from "../lib/hooks";
import type { PlaceNoun } from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";
import { wait } from "../lib/wait";
import { type ReadAt, SIGN_IN_OFF, useAudience } from "./CollectionSharing";
import { type ReadableCollections, REFRESH_TRIES, REFRESH_WAIT_MS, treeOrder } from "./LibraryCollections";

/** The Library's collections, as the destination field lists them. */
export interface SourceDestinations {
  /** The Library's whole-list read: its last answer and its failure. */
  collections: Pick<ReadableCollections, "kept" | "error">;
  /** Titles two collections share (`repeatedTitles`): those show their address too. */
  repeated: Set<string>;
  /** Every collection the person can read, by name. */
  byName: Map<string, CollectionEntry>;
  /** Show a collection in the Library. */
  onOpenPlace: (collection: string) => void;
}

/** What two reads of an audience are compared by: per collection of the way up, its name and
 *  the sorted subjects of its active grants, with the cut and failed marks, then the parent
 *  the list leaves out. Roles are left out: they do not change who can see. */
export function audienceStamp(grants: ReadAt[], above: string | null): string {
  return JSON.stringify([
    grants.map((g) => [
      g.namespace,
      g.rows
        .filter((r) => r.status === "active")
        .map((r) => r.subject)
        .sort(),
      !!g.cut,
      !!g.failed,
    ]),
    above,
  ]);
}

/** Whether the place picked takes a new source: read once per pick, from its source list. */
type Takes = { namespace: string; answer: "yes" | "no" | { error: unknown } };

/** Whether this deployment adds document sources, as the source list of a person's own
 *  place answers it. */
type Adds = "reading" | "yes" | "off" | "absent" | { error: unknown };

/** A collection New collection selected. `entry` is built from the create answer and offered
 *  until the Library's list holds the collection: null from then on, so one the list drops
 *  later is gone. `made`: the answer says this dialog made it. */
type Created = { namespace: string; entry: CollectionEntry | null; made: boolean };

/** How a replica that has not caught up refuses a read of a collection made a moment ago:
 *  as one the caller does not reach, or as a missing one. */
function notYet(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 403 || error.status === 404);
}

/** Under the create dialog's Inside field: who can see the parent picked, and so the
 *  collection made inside it, in the Library header's words. */
function ParentAudience({
  org,
  parent,
  byName,
  repeated,
  truncated,
}: {
  org: string;
  parent: CollectionEntry;
  byName: Map<string, CollectionEntry>;
  repeated: Set<string>;
  truncated: boolean;
}) {
  const audience = useAudience({
    org,
    collection: parent,
    byName,
    repeated,
    truncated,
    // Retry stays in the create dialog, on the field the line describes.
    retryFocus: () => document.getElementById(CREATE_COLLECTION_PARENT_ID)?.focus(),
  });
  return (
    <div role="status" aria-busy={audience.reading || undefined} className="space-y-1">
      <p>{`Everyone who can see ${distinctTitle(parent, repeated)} will see it.`}</p>
      <div className="flex">{audience.line}</div>
    </div>
  );
}

export function AddSourceToDestination({
  org,
  opened,
  own = "",
  admin,
  destinations,
  onOpenChange,
  onAdded,
  onAssigned,
}: {
  org: string;
  /** The place the dialog opened from: offered first, whatever the list's state. Null from a
   *  person's own place (`own`), which takes no source: nothing is picked yet. */
  opened: { namespace: string; label: string; noun: PlaceNoun } | null;
  /** The person's own place, when the dialog opened from it. */
  own?: string;
  /** The caller administers the place it opened from. */
  admin: boolean;
  destinations: SourceDestinations;
  onOpenChange: (open: boolean) => void;
  /** `shared`: everyone who can see `to` reads the source's copies. `complete`: false when
   *  the server stored the source without a field the form sent, which the dialog says. */
  onAdded: (name: string, to: { namespace: string; title: string }, shared: boolean, complete: boolean) => void;
  /** A source was assigned to a worker subject at `to`. `answered`: the server answered the
   *  save; false when its answer was lost. */
  onAssigned?: (name: string, to: { namespace: string; title: string } | undefined, answered: boolean) => void;
}) {
  const subject = useStore((s) => s.whoami?.subject ?? "");
  const { collections } = destinations;
  const listed = collections.kept?.rows ?? null;
  const [pick, setPick] = useState<string | null>(opened?.namespace ?? null);
  // The pick left the Library's list while the dialog was open.
  const [gone, setGone] = useState(false);
  const selectId = useId();
  const describedBy = useId();
  const focusSelect = () => document.getElementById(selectId)?.focus();

  // A person's own place offers Add with no source read behind it, so its source list is
  // read here, once, before a collection can be made for a source this deployment refuses.
  const [adds, setAdds] = useState<Adds>(own ? "reading" : "yes");
  const [asked, setAsked] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      if (!own) return;
      try {
        const r = await listKnowledgeSources({ org, namespace: own }, { signal });
        if (live()) setAdds(r.self_service !== false ? "yes" : "off");
      } catch (error) {
        if (live()) setAdds(isOpAbsent(error) ? "absent" : { error });
      }
    },
    [org, own, asked],
  );
  // The form took the place of the line the dialog opened on: its first field takes the focus.
  const formShown = adds === "yes";
  useEffect(() => {
    if (own && formShown) document.getElementById(selectId)?.focus();
  }, [own, formShown, selectId]);
  const retryAdds = () => {
    setAdds("reading");
    setAsked((n) => n + 1);
  };

  const [created, setCreated] = useState<Created[]>([]);
  const [creating, setCreating] = useState(false);
  const createVersion = useRef(0);
  // Create picked a collection: as its dialog closes the focus goes to the select.
  const selected = useRef(false);
  // The destination the source was added to, once one was.
  const addedTo = useRef<string | null>(null);
  // The destination an add was sent to and has not answered (`SourceDestination.adding`).
  const adding = useRef<string | null>(null);
  useEffect(() => {
    setCreated((all) =>
      all.some((c) => c.entry && destinations.byName.has(c.namespace))
        ? all.map((c) => (c.entry && destinations.byName.has(c.namespace) ? { ...c, entry: null } : c))
        : all,
    );
  }, [destinations.byName]);
  // What the create answers hold that the list does not: a list cut short may never hold it.
  const built = useMemo(
    () => created.flatMap((c) => (c.entry && !destinations.byName.has(c.namespace) ? [c.entry] : [])),
    [created, destinations.byName],
  );
  const rows = useMemo(() => (built.length ? [...(listed ?? []), ...built] : listed), [listed, built]);
  const byName = useMemo(
    () =>
      built.length
        ? new Map([...destinations.byName, ...built.map((c) => [c.namespace, c] as const)])
        : destinations.byName,
    [destinations.byName, built],
  );
  const repeated = useMemo(
    () => (built.length ? repeatedTitles(rows ?? []) : destinations.repeated),
    [built, rows, destinations.repeated],
  );
  // The dialog closes as this unmounts: on its own close, or as the Library leaves the place
  // it opened on, which asks for no close. Nothing removes a collection nobody asked to
  // delete: the person is told that each one this dialog made stays, from the last render.
  // One whose add has not answered is left out: the server may yet store its source.
  const last = useRef({ created, byName, repeated });
  last.current = { created, byName, repeated };
  useEffect(
    () => () => {
      for (const c of last.current.created) {
        const empty = c.made && c.namespace !== addedTo.current && c.namespace !== adding.current;
        const left = empty ? last.current.byName.get(c.namespace) : undefined;
        if (left) toast(`${distinctTitle(left, last.current.repeated)} stays in Documents, with no source.`, "info");
      }
    },
    [],
  );

  const openedCollection = opened?.noun === "collection" ? (byName.get(opened.namespace) ?? null) : null;
  const openedTitle = openedCollection ? distinctTitle(openedCollection, repeated) : (opened?.label ?? "");
  const openedNamespace = opened?.namespace ?? null;
  const openedNoun = opened?.noun ?? null;
  // The opening place once, then every collection the person writes that is not a person's own.
  const options = useMemo(
    () => [
      ...(openedNamespace !== null
        ? [
            {
              namespace: openedNamespace,
              label: openedNoun === "namespace" ? namespaceLabel(openedNamespace) : openedTitle,
              depth: 0,
            },
          ]
        : []),
      ...treeOrder(rows ?? [])
        .filter(({ c }) => !c.personal && c.role !== "viewer" && c.namespace !== openedNamespace)
        .map(({ c, depth }) => ({ namespace: c.namespace, label: distinctTitle(c, repeated), depth })),
    ],
    [rows, repeated, openedNamespace, openedNoun, openedTitle],
  );
  useEffect(() => {
    // Deleted, or the person's role there revoked: no call may name it any more.
    if (listed === null || pick === null || pick === openedNamespace) return;
    if (options.some((o) => o.namespace === pick)) return;
    setPick(null);
    setGone(true);
  }, [listed, pick, options, openedNamespace]);
  const pickTo = (namespace: string) => {
    setPick(namespace);
    setGone(false);
  };

  const elsewhere = pick !== null && pick !== openedNamespace ? pick : null;
  // Anything but the opening place when that is a namespace is a collection, whose audience
  // is read from the grants of the collection that exists.
  const isCollection = pick !== null && (elsewhere !== null || openedNoun === "collection");
  const collection = isCollection && pick !== null ? (byName.get(pick) ?? null) : null;
  const title = collection ? distinctTitle(collection, repeated) : pick !== null && !elsewhere ? openedTitle : "";
  const truncated = collections.kept?.truncated ?? false;
  const audience = useAudience({
    org,
    collection,
    byName,
    repeated,
    truncated,
    // Retry stays in the dialog: the focus goes back to the select the line describes.
    retryFocus: focusSelect,
  });

  // A collection this dialog made a moment ago. A replica that has not caught up refuses its
  // reads or names no grant on it: such an answer is read again, at the bound the Library
  // waits for a new collection with, and is then a failed read. It is never an audience.
  const fresh = created.some((c) => c.made && c.namespace === pick);
  const early =
    fresh &&
    !audience.signInOff &&
    audience.answered &&
    (audience.failed ? notYet(audience.error) : !audience.grants?.[0]?.rows.some((r) => r.status === "active"));
  const [tries, setTries] = useState({ at: "", n: 0 });
  const tried = tries.at === pick ? tries.n : 0;
  const again = early && !audience.reading && tried < REFRESH_TRIES - 1;
  const readAgain = audience.refresh;
  useEffect(() => {
    if (!again) return;
    const timer = setTimeout(() => {
      setTries({ at: pick ?? "", n: tried + 1 });
      readAgain();
    }, REFRESH_WAIT_MS);
    return () => clearTimeout(timer);
    // `readAgain` is a new function on every render and only asks for the read.
  }, [again, pick, tried]);
  const earlyReading = early && (audience.reading || tried < REFRESH_TRIES - 1);

  const [takes, setTakes] = useState<Takes | null>(null);
  const [takesAsked, setTakesAsked] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      if (!elsewhere) return;
      for (let attempt = 1; ; attempt++) {
        try {
          const r = await listKnowledgeSources({ org, namespace: elsewhere }, { signal });
          if (live()) setTakes({ namespace: elsewhere, answer: r.accepts_sources !== false ? "yes" : "no" });
          return;
        } catch (error) {
          if (!live()) return;
          if (!fresh || attempt >= REFRESH_TRIES || !notYet(error)) {
            setTakes({ namespace: elsewhere, answer: { error } });
            return;
          }
        }
        await wait(REFRESH_WAIT_MS, signal);
      }
    },
    [org, elsewhere, fresh, takesAsked],
  );
  // The opening place offered Add, so it takes sources.
  const taking = elsewhere === null ? "yes" : takes?.namespace === elsewhere ? takes.answer : "reading";

  // Who can see the pick, in the review's words, and what a check of it answers for. A
  // collection the list does not hold, or whose grants are unread, has neither.
  let who = "";
  let stamp = "";
  if (pick !== null && !isCollection) {
    who = `Whoever reads the namespace ${pick} reads what it imports.`;
    stamp = `namespace ${pick}`;
  } else if (collection && audience.signInOff) {
    who = `Who can see it: ${SIGN_IN_OFF.who} · ${SIGN_IN_OFF.how}`;
    stamp = "sign-in off";
  } else if (collection && audience.grants && audience.words && !early) {
    who = `Who can see it: ${[audience.words.who, audience.words.how].filter(Boolean).join(" · ")}`;
    stamp = audienceStamp(audience.grants, audience.above);
  }

  // A connected account's owner needs a grant in their own name on the place itself. Said
  // only when its grants were read whole and none names the person as writer or admin.
  const ownGrants = collection && !audience.signInOff && !early ? audience.grants?.[0] : undefined;
  const mine = mySpellings(subject, audience.grants?.flatMap((g) => g.rows) ?? []);
  const named =
    !ownGrants ||
    ownGrants.cut ||
    !subject ||
    ownGrants.rows.some((r) => r.status === "active" && r.role !== "viewer" && namesMe(r, mine));
  const hint = named
    ? ""
    : `${title} gives you access through a group or a collection above it. A connected account needs a grant in your own name: ask an admin of ${title} to add you as a writer, or use a collection you created.`;

  // Add runs only on a check that answered for `stamp`: the check's fingerprint holds it.
  const confirm = async (): Promise<AudienceConfirmed> => {
    // A namespace reads no grants, and with sign-in off they decide nothing.
    if (!collection || audience.signInOff) return { kind: "same" };
    try {
      const grants = await audience.again();
      if (audienceStamp(grants, audience.above) === stamp) return { kind: "same" };
      // A parent whose grants the check read and this read could not: a failed read, not
      // another audience. One the check already found unread is part of its stamp.
      const unread = grants.find(
        (g) => g.failed && !audience.grants?.some((was) => was.failed && was.namespace === g.namespace),
      );
      if (!unread) return { kind: "changed" };
      const parent = `${audience.titleOf(unread.namespace)}, a collection above ${title}`;
      return {
        kind: "failed",
        words: unread.refused
          ? `Nothing was added. Who can see ${parent}, isn't shown to you: check again.`
          : `Nothing was added. Couldn't read who can see ${parent}: check again.`,
      };
    } catch (e) {
      const refused = e instanceof ApiError && e.status === 403;
      const what = refused ? `Who can see ${title} isn't shown to you` : `Couldn't read who can see ${title}`;
      return { kind: "failed", words: `Nothing was added. ${what}: ${errorLine(e, { read: true })}` };
    }
  };

  // New collection selects what its Create answers: the collection made, or the one the
  // title already names there, which keeps the audience its grants give it.
  const select = (r: CollectionCreated) => {
    setCreated((all) =>
      all.some((c) => c.namespace === r.namespace)
        ? all
        : [
            ...all,
            {
              namespace: r.namespace,
              // The creator administers what they made; one found by its title they write.
              entry: {
                namespace: r.namespace,
                parent: r.parent,
                title: r.title ?? "",
                personal: false,
                role: r.created ? "admin" : "writer",
              },
              made: r.created,
            },
          ],
    );
    pickTo(r.namespace);
    selected.current = true;
  };
  const parents = useMemo(() => (rows ?? []).filter(canHold), [rows]);

  const field = (
    <div className="space-y-1.5">
      <div className="flex items-end gap-2">
        <div className="min-w-0 flex-1">
          <Select
            id={selectId}
            label="Destination"
            // No value, not "": the select shows its placeholder only with none selected.
            value={pick ?? undefined}
            placeholder={opened ? "Pick a place" : "Pick a collection"}
            onSelect={pickTo}
            triggerProps={{ "aria-describedby": describedBy }}
            showSearch
          >
            {options.map((o) => (
              <Select.Item key={o.namespace} value={o.namespace}>
                <span className="collection-depth" style={{ "--depth": o.depth } as CSSProperties}>
                  {o.label}
                </span>
              </Select.Item>
            ))}
          </Select>
        </div>
        {/* Beside the field, not an option of it: only its dialog's own Create makes one. */}
        <Button type="secondary" htmlType="button" iconLeft="plus" onClick={() => setCreating(true)}>
          New collection
        </Button>
      </div>
      {/* The select's description: who can see the pick, and whether it takes a source. */}
      <div
        id={describedBy}
        role="status"
        aria-busy={audience.reading || earlyReading || taking === "reading" || undefined}
        className="space-y-1 text-sm text-text-muted"
      >
        {pick !== null && !isCollection && <p>{who}</p>}
        {collection && !early && <div className="flex">{audience.line}</div>}
        {earlyReading && <p>Reading who can see it…</p>}
        {early && !earlyReading && (
          <p className="flex flex-wrap items-center gap-1.5">
            <span role="alert">
              {audience.failed
                ? `Couldn't read who can see it: ${errorLine(audience.error, { read: true })}`
                : "Couldn't read who can see it: its grants are not listed yet."}
            </span>
            <Link
              component="button"
              type="button"
              size="sm"
              onClick={() => {
                focusSelect();
                setTries({ at: pick ?? "", n: 0 });
                audience.refresh();
              }}
            >
              Retry
            </Link>
          </p>
        )}
        {taking === "no" && <p>This collection takes no new document sources.</p>}
        {typeof taking === "object" && (
          <p className="flex flex-wrap items-center gap-1.5">
            <span>{`Couldn't read whether ${title} takes document sources: ${errorLine(taking.error, { read: true })}`}</span>
            {fresh && (
              <Link
                component="button"
                type="button"
                size="sm"
                onClick={() => {
                  focusSelect();
                  setTakes(null);
                  setTakesAsked((n) => n + 1);
                }}
              >
                Retry
              </Link>
            )}
          </p>
        )}
        {gone && pick === null && <p>That collection is no longer listed: pick another.</p>}
      </div>
      <CollectionsListNote state={collectionsListState(collections)} />
    </div>
  );

  let closed: SourceDestination["closed"];
  if (adds === "reading") closed = <Loading layout="inline" label="Reading whether document sources can be added" />;
  else if (adds === "off")
    closed = <p className="text-sm text-text-muted">Adding document sources is turned off on this deployment.</p>;
  else if (adds === "absent")
    closed = <p className="text-sm text-text-muted">Document sources are not available on this deployment yet.</p>;
  else if (adds !== "yes")
    closed = (
      <div className="space-y-2">
        <ErrorNote>
          {`Couldn't read whether document sources can be added: ${errorLine(adds.error, { read: true })}`}
        </ErrorNote>
        <Button type="secondary" htmlType="button" onClick={retryAdds}>
          Retry
        </Button>
      </div>
    );

  const destination: SourceDestination = {
    field,
    namespace: pick,
    title,
    noun: isCollection || openedNoun === null ? "collection" : openedNoun,
    who,
    stamp,
    ready: who !== "" && taking === "yes",
    admin: pick !== null && pick === openedNamespace ? admin : collection?.role === "admin",
    hint,
    confirm,
    adding,
    closed,
  };
  return (
    <>
      <AddSourceDialog
        open
        org={org}
        namespace={openedNamespace ?? ""}
        label={opened?.label ?? ""}
        noun={openedNoun ?? "collection"}
        destination={destination}
        onOpenChange={onOpenChange}
        onAdded={(name, to, shared, complete) => {
          if (!to) return;
          addedTo.current = to.namespace;
          onAdded(name, to, shared, complete);
        }}
        onAssigned={(name, to, answered) => {
          if (!to) return;
          // Saved, or sent with its answer lost: either way the destination may hold a
          // source, so a collection made here is not reported as left with none.
          addedTo.current = to.namespace;
          onAssigned?.(name, to, answered);
        }}
      />
      {/* Mounted per open, at the top level: its own Create is the only thing that makes one. */}
      {creating && (
        <CreateCollectionDialog
          open
          onOpenChange={setCreating}
          org={org}
          parents={parents}
          claimCreateVersion={() => {
            createVersion.current += 1;
            return createVersion.current;
          }}
          onCreated={(_name, version, answer) => {
            if (version === createVersion.current) select(answer);
          }}
          parentAudience={(parent) => {
            const c = byName.get(parent);
            return (
              c && (
                <ParentAudience
                  key={parent}
                  org={org}
                  parent={c}
                  byName={byName}
                  repeated={repeated}
                  truncated={truncated}
                />
              )
            );
          }}
          onCloseAutoFocus={(e) => {
            // Cancel returns the focus to New collection; Create moves it to the pick it made.
            if (!selected.current) return;
            selected.current = false;
            e.preventDefault();
            focusSelect();
          }}
        />
      )}
    </>
  );
}
