import { Icon } from "@clickhouse/click-ui/Icon";

/** Click UI's ClickHouse logo, as the ClickHouse site's header draws it, and the product's name. */
export function LoomBrand({ compact = false }: { compact?: boolean }) {
  return (
    <span className="inline-flex items-center gap-2.5 text-text" aria-hidden="true">
      {/* No ClickUIProvider is mounted, so Icon would draw the light theme's dark logo. */}
      <Icon name="clickhouse" theme="dark" size="xl" className="flex-none" />
      {!compact && <span className="text-xl font-semibold leading-none">Loom</span>}
    </span>
  );
}
