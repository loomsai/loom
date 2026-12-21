"""A memory excerpt attached to a code result or symbol definition."""

from typing import Annotated, Any

from pydantic import TypeAdapter
from typing_extensions import TypedDict

from server.core.content_tag import CONTENT
from server.memory.domain.use_guidance import UseGuidance


class CodeLesson(TypedDict, total=False):
    memory_key: str
    namespace: str
    excerpt: str
    code_state: str
    path: Annotated[str, CONTENT]
    changed_since: str
    code_moved: Annotated[list[dict[str, Any]], CONTENT]
    rev: str
    first_written: str
    supersedes_key: str
    suggestion: Annotated[str, CONTENT]
    owner_symbol: Annotated[str, CONTENT]
    linked_symbols: Annotated[list[str], CONTENT]
    use_guidance: UseGuidance


code_lessons = TypeAdapter(list[CodeLesson])
