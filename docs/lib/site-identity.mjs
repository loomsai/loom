export const siteUrl = "https://loom.clickhouse.com/";
export const repositoryUrl = "https://github.com/ClickHouse/loom";
export const siteDescription =
  "ClickHouse Loom is memory for coding agents, linked to your code. An open-source, self-hosted server for shared memory, a code index, document search, decision records, and run history. A lesson that names a function or file is flagged when that code changes.";

export const application = {
  "@type": "SoftwareApplication",
  "@id": `${siteUrl}#application`,
  name: "ClickHouse Loom",
  applicationCategory: "DeveloperApplication",
  description: siteDescription,
  url: siteUrl,
  license: "https://www.apache.org/licenses/LICENSE-2.0",
  isAccessibleForFree: true,
  sameAs: [
    repositoryUrl,
    "https://pypi.org/project/clickhouse-loom/",
    "https://www.npmjs.com/package/@clickhouse/loom",
    "https://glama.ai/mcp/servers/ClickHouse/loom",
  ],
  publisher: { "@id": `${siteUrl}#publisher` },
};

export const publisher = {
  "@type": "Organization",
  "@id": `${siteUrl}#publisher`,
  name: "ClickHouse",
  url: "https://clickhouse.com/",
};

export const website = {
  "@type": "WebSite",
  "@id": `${siteUrl}#website`,
  name: "ClickHouse Loom",
  alternateName: "Loom by ClickHouse",
  url: siteUrl,
  publisher: { "@id": publisher["@id"] },
};

export const software = {
  "@type": "SoftwareSourceCode",
  "@id": `${siteUrl}#software`,
  name: website.name,
  description: siteDescription,
  url: siteUrl,
  codeRepository: repositoryUrl,
  license: "https://www.apache.org/licenses/LICENSE-2.0",
  publisher: { "@id": publisher["@id"] },
  mainEntityOfPage: { "@id": `${siteUrl}#page` },
  subjectOf: { "@id": `${siteUrl}docs#page` },
};
