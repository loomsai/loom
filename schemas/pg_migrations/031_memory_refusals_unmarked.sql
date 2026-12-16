-- An 'unmarked' hint beside each stored literal longer than 8 tokens (refusals.ANCHOR)
-- without its 'anchored' mark (docs/architecture/memory-consent.md).
INSERT INTO loom.memory_refusals (org, namespace, agent, user_id, session_id, scope_kind,
    scope_value, actor, source_class, kind, units, digest, created_at)
SELECT l.org, l.namespace, l.agent, l.user_id, l.session_id, l.scope_kind, l.scope_value,
    l.actor, l.source_class, 'unmarked', l.units, l.digest, l.created_at
FROM loom.memory_refusals l
WHERE l.kind = 'literal' AND l.units > 8
    AND NOT EXISTS (SELECT 1 FROM loom.memory_refusals m
        WHERE (m.org, m.scope_kind, m.scope_value, m.user_id, m.kind, m.units, m.digest)
            = (l.org, l.scope_kind, l.scope_value, l.user_id, 'anchored', l.units, l.digest))
ON CONFLICT DO NOTHING;
