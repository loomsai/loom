/**
 * The Library's property filters and Hide replaced, which the server reads over every page:
 * documents whose frontmatter property equals a value, for every pair, and leaving out the
 * documents a live document replaces.
 */
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { KnowledgeEntry } from "../api";
import { Chip } from "../components/ui";
import { docsText } from "../lib/docsText";

/** How many property filters one list takes (`knowledge.list`'s `property_equals`). */
const PROPERTY_FILTERS_MAX = 4;
/** The longest value a property filter takes: the list refuses a longer one. */
const PROPERTY_VALUE_CHARS_MAX = 256;

export interface PropertyFilter {
  /** Property key → the value it must equal. */
  properties: Record<string, string>;
  hideReplaced: boolean;
}

/** What `knowledge.list` is sent for the filters; each is sent only when set. */
export const propertyOptions = (f: PropertyFilter) => ({
  propertyEquals: f.properties,
  excludeReplaced: f.hideReplaced,
});

/** The fields the filters send, which an older server ignores. */
export const propertySent = (f: PropertyFilter): string[] => [
  ...(Object.keys(f.properties).length ? ["property_equals"] : []),
  ...(f.hideReplaced ? ["exclude_replaced"] : []),
];

export const propertyFiltered = (f: PropertyFilter) => propertySent(f).length > 0;

/** The property keys of the loaded rows, each with its distinct values, both sorted. */
export function propertyValues(rows: readonly KnowledgeEntry[]): Record<string, string[]> {
  const byKey = new Map<string, Set<string>>();
  for (const r of rows)
    for (const [k, v] of Object.entries(r.properties ?? {})) byKey.set(k, (byKey.get(k) ?? new Set()).add(v));
  const sorted = [...byKey].sort(([a], [b]) => (a < b ? -1 : 1));
  return Object.fromEntries(sorted.map(([k, held]) => [k, [...held].sort()]));
}

/**
 * A chip per property filter, a key of the loaded rows' properties with a value, typed or
 * picked from the loaded rows' values of that key, to add one (up to four), and Hide
 * replaced. The first property filter switches Hide replaced on, which stays a switch the
 * person can turn off.
 */
export function LibraryPropertyFilters({
  filter,
  values,
  onChange,
}: {
  filter: PropertyFilter;
  /** `propertyValues` of the loaded rows. */
  values: Readonly<Record<string, readonly string[]>>;
  onChange: (f: PropertyFilter) => void;
}) {
  const [key, setKey] = useState("");
  const [value, setValue] = useState("");
  const suggestions = useId();
  const keys = Object.keys(values);
  const set = Object.entries(filter.properties);
  const full = set.length >= PROPERTY_FILTERS_MAX;
  const add = () => {
    if (!key || !value.trim()) return;
    onChange({
      properties: { ...filter.properties, [key]: value.trim() },
      hideReplaced: set.length === 0 || filter.hideReplaced,
    });
    setValue("");
  };
  const remove = (k: string) => {
    const { [k]: _, ...rest } = filter.properties;
    onChange({ ...filter, properties: rest });
  };
  return (
    <div className="mb-3 flex flex-wrap items-end gap-2">
      {set.map(([k, v]) => (
        <Chip
          key={k}
          label={docsText("ui.links.filter_chip", { key: k, value: v })}
          selected
          onRemove={() => remove(k)}
        />
      ))}
      {full ? (
        <span className="text-xs text-text-muted">
          {docsText("ui.links.filter_max", { n: String(PROPERTY_FILTERS_MAX) })}
        </span>
      ) : (
        keys.length > 0 && (
          <form
            className="flex flex-wrap items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              add();
            }}
          >
            <Select label={docsText("ui.links.property")} value={key || undefined} onSelect={setKey} className="w-40">
              {keys.map((k) => (
                <Select.Item key={k} value={k}>
                  {k}
                </Select.Item>
              ))}
            </Select>
            <div className="w-40">
              <TextField
                label={docsText("ui.links.value")}
                value={value}
                maxLength={PROPERTY_VALUE_CHARS_MAX}
                onChange={setValue}
                list={suggestions}
                autoComplete="off"
              />
              <datalist id={suggestions}>
                {(values[key] ?? []).map((v) => (
                  <option key={v} value={v} />
                ))}
              </datalist>
            </div>
            <Button type="secondary" htmlType="submit" disabled={!key || !value.trim()}>
              {docsText("ui.links.filter_add")}
            </Button>
          </form>
        )
      )}
      <Switch
        label={docsText("ui.links.hide_replaced")}
        checked={filter.hideReplaced}
        onCheckedChange={(on) => onChange({ ...filter, hideReplaced: on === true })}
        orientation="horizontal"
        dir="start"
      />
    </div>
  );
}
