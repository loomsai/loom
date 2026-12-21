import type { NamespaceInfo } from "../../api";
import { fieldServed, NOT_SERVED } from "./tabs";

/** Under a control whose field `namespace.get` left out: why the control is read-only.
 *  Nothing where the server returned the field. */
export function NotServed({ info, field }: { info: NamespaceInfo; field: keyof NamespaceInfo }) {
  return fieldServed(info, field) ? null : <p className="m-0 mt-1 text-xs text-text-muted">{NOT_SERVED}</p>;
}
