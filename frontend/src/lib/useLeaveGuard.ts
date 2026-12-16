import { useEffect, useRef } from "react";
import { forgetSavedNamespace, getSavedNamespace } from "../api";
import { navigationHref, savePick, useStore } from "./state";

type Store = ReturnType<typeof useStore.getState>;

const address = () => window.location.pathname + window.location.search;

/** While `dirty`, a page that holds unsent work is asked about before it is left: `ask`
 *  answers true to leave and lose the work, false to stay. It covers the four ways out:
 *
 *  - a reload or a closed tab: the browser's own prompt (`beforeunload`);
 *  - a navigation (the sidebar, a link, the header search) and a namespace switch: the
 *    store's `navigate` and `setIdentity` wait for the answer. They are wrapped here, for
 *    as long as the page is dirty, so the shell every page boots with carries no guard.
 *    A navigation to the page's own address leaves nothing and is not asked about. A
 *    caller goes on as soon as the call returns: what it then sets in the store (the
 *    document or thread an open action hands to the page it navigates to) is put back
 *    when the answer is to stay;
 *  - Back and Forward: the address has moved by the time a page hears of it. The move is
 *    kept from every other listener and the page's address is put back as a new entry
 *    before the question, so nothing drawn while it is open reads the other address.
 *    Leaving goes back from that entry to the one the move reached. */
export function useLeaveGuard(dirty: boolean, ask: () => Promise<boolean>): void {
  const asking = useRef(ask);
  asking.current = ask;
  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);

    const { navigate, setIdentity } = useStore.getState();
    useStore.setState({
      navigate: (view, opts) => {
        if (navigationHref(view, opts?.query) === address()) return navigate(view, opts);
        const before = useStore.getState();
        const undo: Partial<Store> = {};
        // After the caller's own code has run, and before any answer.
        queueMicrotask(() => {
          const now = useStore.getState();
          for (const key of Object.keys(now) as Array<keyof Store>)
            if (now[key] !== before[key]) Object.assign(undo, { [key]: before[key] });
        });
        void asking.current().then((leave) => (leave ? navigate(view, opts) : useStore.setState(undo)));
      },
      setIdentity: (next) => {
        const now = useStore.getState().identity;
        if (!now || !next || (now.org === next.org && now.namespace === next.namespace)) return setIdentity(next);
        // Before the picker saves its pick as the namespace to open next.
        const savedBefore = getSavedNamespace();
        void asking.current().then((leave) => {
          if (leave) return setIdentity(next);
          // Staying saves this namespace again, unless a link opened it: a link's namespace
          // is never saved, so the pick saved before comes back.
          if (useStore.getState().linkOpened !== now.namespace) savePick(now.namespace);
          else if (savedBefore) savePick(savedBefore);
          else forgetSavedNamespace();
        });
      },
    });

    const here = { address: address(), state: window.history.state };
    // The one move the guard makes itself, after the answer to leave, passes.
    let leaving = false;
    const onMove = (e: PopStateEvent) => {
      if (leaving) {
        leaving = false;
        return;
      }
      // An entry over this page (the assistant's phone sheet) closing is not a way out.
      if (address() === here.address) return;
      e.stopImmediatePropagation();
      window.history.pushState(here.state, "", here.address);
      void asking.current().then((leave) => {
        if (!leave) return;
        leaving = true;
        window.history.back();
      });
    };
    // Capturing: before the shell's listener and the page's own, which were added first.
    window.addEventListener("popstate", onMove, true);

    return () => {
      window.removeEventListener("beforeunload", warn);
      window.removeEventListener("popstate", onMove, true);
      useStore.setState({ navigate, setIdentity });
    };
  }, [dirty]);
}
