-- A removed tracker source's loom.qa_sources row holds no password: tracker.source.remove
-- writes the retired version with password_enc empty. This clears the password each row
-- removed before that still holds, by a version one above the head read (as `loom secrets
-- reseal` writes), so a row an add writes meanwhile, at the server's clock, stays the newer
-- one.
--  * The head is read FINAL and filtered in the subquery: a REPLACE alias is visible to
--    the WHERE of its own SELECT, so a filter there would test the empty password.
--  * A rerun (the runner re-runs every statement of a file that did not finish) finds no
--    removed head holding a password where the first run wrote one, and writes only the rest.
INSERT INTO loom.qa_sources
SELECT * REPLACE ('' AS password_enc, version + 1 AS version)
FROM (
    SELECT * FROM loom.qa_sources FINAL
    WHERE NOT active AND password_enc != ''
);
