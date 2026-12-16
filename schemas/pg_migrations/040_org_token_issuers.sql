-- An org's own end-user token issuers (docs/architecture/security.md, "An org's own
-- end-user issuers"), set by the org's admin with org.issuers.set. A token whose `iss` is
-- an enabled row's and whose `org` claim is the row's org verifies with the keys at
-- `jwks_url`. The key leads with org, the order an org's deletion walks it in. No foreign
-- key to loom.orgs: a deployment with no router writes no loom.orgs row.
CREATE TABLE IF NOT EXISTS loom.org_token_issuers (
    org text COLLATE "C" NOT NULL,
    issuer text NOT NULL,
    -- An https JWKS URL at a public host, vetted at each fetch.
    jwks_url text NOT NULL,
    -- The `aud` values its tokens may carry; empty takes the deployment's audience.
    audiences text[] NOT NULL DEFAULT '{}',
    enabled boolean NOT NULL DEFAULT true,
    -- Raised by every change, so each process's copy knows it changed.
    version bigint NOT NULL DEFAULT 1,
    PRIMARY KEY (org, issuer)
);
