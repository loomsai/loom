-- A removed repository's loom.code_repos row holds no fetch token: code.repo.remove writes
-- the retired version with github_token_enc empty. This clears the token each row removed
-- before that still holds, by a version one above the head read (as `loom secrets reseal`
-- writes), so a row an add writes meanwhile, at the server's clock, stays the newer one.
--  * The head is read FINAL and filtered in the subquery: a REPLACE alias is visible to
--    the WHERE of its own SELECT, so a filter there would test the empty token.
--  * A rerun (the runner re-runs every statement of a file that did not finish) finds no
--    removed head holding a token where the first run wrote one, and writes only the rest.
INSERT INTO loom.code_repos
SELECT * REPLACE ('' AS github_token_enc, version + 1 AS version)
FROM (
    SELECT * FROM loom.code_repos FINAL
    WHERE NOT active AND github_token_enc != ''
);
