-- Password accounts carried over to single sign-on, under the Postgres authority
-- (server/auth/pg_sso_links.py): one row per (org, namespace, email), rewritten in place by
-- a link or an unlink, `linked` false for an unlink. A row says the account is the email's
-- owner's: its owner proved the password once from an SSO sign-in, an operator vouched for
-- its domain, or the IdP signed the passwordless account's evidence (`hosted_domain`,
-- `issuer`). The sign-in, grant and SCIM reads join it to `loom.namespaces` on the primary
-- key, and read an email's links across orgs on `sso_links_by_email`. Copied from
-- ClickHouse by the upgrade's one-time boot step `table_copied:sso_links`
-- (server/core/mode_steps.py), every row, unlinked ones too. No sweep: as in ClickHouse,
-- rows are kept.
CREATE TABLE IF NOT EXISTS loom.sso_links (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    email text NOT NULL,
    linked boolean NOT NULL,
    linked_by text NOT NULL DEFAULT '',
    linked_at timestamptz(3) NOT NULL,
    hosted_domain text NOT NULL DEFAULT '',
    issuer text NOT NULL DEFAULT '',
    PRIMARY KEY (org, namespace, email)
);

-- An email's links in every org: the deployment IdP's sign-in, an account's reactivation
-- and the operator's link listing name no org.
CREATE INDEX IF NOT EXISTS sso_links_by_email ON loom.sso_links (email);
