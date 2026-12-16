-- An org's own OIDC sign-in connections (docs/architecture/security.md, "An org's own
-- sign-in connection"), set by the org's admin with org.sso.set. One row is one IdP
-- application; at most one row of an org is enabled. The key leads with org, the order an
-- org's deletion walks it in. No foreign key to loom.orgs: a deployment with no router
-- writes no loom.orgs row.
CREATE TABLE IF NOT EXISTS loom.org_oidc_connections (
    org text COLLATE "C" NOT NULL,
    connection_id uuid NOT NULL,
    issuer text NOT NULL,
    client_id text NOT NULL,
    -- secrets_at_rest.seal's token under the root keyring; `loom secrets reseal` seals it
    -- again under a new root.
    client_secret_sealed text NOT NULL,
    -- The domains a first sign-in's verified email must be at to get an account; empty
    -- admits every domain.
    email_domains text[] NOT NULL DEFAULT '{}',
    -- The role a sign-in through the connection carries, unless admin_group lists them.
    jit_role text NOT NULL CHECK (jit_role IN ('viewer', 'writer')),
    -- The IdP group whose members sign in as the org's admin; '' names none.
    admin_group text NOT NULL DEFAULT '',
    enabled boolean NOT NULL DEFAULT true,
    -- Raised by every change, so each process's copy and every session started at an older
    -- version know it changed.
    version bigint NOT NULL DEFAULT 1,
    PRIMARY KEY (org, connection_id),
    UNIQUE (org, issuer),
    -- An enabled connection closes the org's other ways in, so its admins sign in through
    -- it: without an admin group nobody could sign in able to change it.
    CONSTRAINT org_oidc_connections_admin_group CHECK (admin_group <> '' OR NOT enabled)
);

CREATE UNIQUE INDEX IF NOT EXISTS org_oidc_connections_one_enabled
    ON loom.org_oidc_connections (org) WHERE enabled;
