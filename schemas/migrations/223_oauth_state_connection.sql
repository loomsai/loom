-- The org sign-in connection a code, device grant or sign-in session came through, and the
-- issuer it had then (server/auth/oauth_store.py). '' for a session of the deployment's own
-- sign-in. A refresh of a session that names a connection asks that connection's identity
-- provider, and ends the session once the connection is gone, disabled or names another
-- issuer.
ALTER TABLE loom.oauth_state
    ADD COLUMN IF NOT EXISTS `connection_id` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `connection_issuer` String DEFAULT '';
