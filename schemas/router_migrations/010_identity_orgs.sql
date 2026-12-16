-- The email-to-org index (docs/architecture/cells.md, "Platform sign-in"): which orgs a
-- person holds an account in, holds an email grant in, or owns as a personal org, keyed by
-- an HMAC of the normalized email under a router-only lookup key, so no plain email is
-- stored. Only the router writes it, through the cells' identity routes. Placements are
-- never deleted, so the reference holds after an org's deletion, whose deleted post
-- deletes the org's rows.
CREATE TABLE IF NOT EXISTS loom_router.identity_orgs (
    email_key bytea NOT NULL,
    -- The LOOM_ROUTER_IDENTITY_LOOKUP_KEYS entry the key was made under.
    key_id smallint NOT NULL,
    org text COLLATE "C" NOT NULL REFERENCES loom_router.placements (org),
    role text NOT NULL CHECK (role IN ('owner', 'member', 'invited')),
    -- An SSO account, or a password account linked to the email; never for an invitation.
    verified boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    -- The last add of the row: the reconcile deletes what its pass did not see.
    seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (email_key, org)
);
CREATE INDEX IF NOT EXISTS identity_orgs_by_org ON loom_router.identity_orgs (org, seen_at);
CREATE INDEX IF NOT EXISTS identity_orgs_by_key_id ON loom_router.identity_orgs (key_id);
