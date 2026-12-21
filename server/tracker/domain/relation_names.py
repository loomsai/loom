"""A namespace's relation registry as the tracker reads `edges.rel_type`.

A view may write a relation's name or any alias the namespace's registry gives it
(`namespace.register_ontology`), and a reader answers the name. A reader matches the
stored value exactly: registered spellings are lower-case letters, digits and
underscores, and the case folding `normalise` applies to an upstream spelling does not
apply to a stored row. A retired relation keeps its spellings, since its stored edges
stay served. An inverse spelling is left out: an edge row states its direction by
`from_id` and `to_id`, so a row spelled by an inverse would be served backwards. A
pending relation, which `normalise` refuses, and a memory verb, which claims no
spelling, are left out too, and a spelling the registry does not map is not served.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from server.identity.domain.relations import RelationIndex

# The statuses whose relations a reader serves: a retired relation's stored edges stay.
_SERVED: Final = frozenset({"accepted", "tombstoned"})


@dataclass(frozen=True, slots=True)
class RelationNames:
    # stored spelling -> relation name; a name is its own spelling
    by_spelling: Mapping[str, str]

    @classmethod
    def of(cls, index: RelationIndex) -> RelationNames:
        """The forward spellings of each accepted or retired relation of the index. A
        spelling the index drops (one two namespace entries claim) is absent here too."""
        served = {
            name
            for name, rel in index.relations.items()
            if rel.status in _SERVED and rel.has_relation_fields()
        }
        return cls(
            {
                spelling: name
                for spelling, (name, inverse) in index.spellings.items()
                if not inverse and name in served
            }
        )

    def spellings(self, *names: str) -> list[str]:
        """The sorted spellings of `names`; [] when the registry has none of them."""
        wanted = set(names)
        return sorted(s for s, name in self.by_spelling.items() if name in wanted)

    def every(self) -> list[str]:
        """Every spelling, sorted: the filter of a read that asks for no relation."""
        return sorted(self.by_spelling)

    def names(self, spellings: list[str]) -> list[str]:
        """The relation name of each spelling, in the same order: the `transform` arrays."""
        return [self.by_spelling.get(s, "") for s in spellings]
