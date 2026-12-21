-- A namespace's attribution opt-out list: the people whose stored and later meeting maps
-- read them as `Participant`, their name and email out of the participants and speaker
-- keys, their words kept (docs/features/namespaces-and-sharing.md, Attribution opt-out).
-- A JSON array of entries, each an email's keyed hash (`person_hash`), the keyed hashes of
-- the display names given with it, a masked hint and who added it when: never an address
-- in clear. An older build's namespace.register writes the registry row without the
-- column, which resets it, so the list is changed only once every live replica runs this
-- migration (attribution_optout.ATTRIBUTION_OPT_OUT_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `attribution_opt_out` String DEFAULT '[]';
