"""Invalid code-shaped regexes give callers a concrete syntax correction."""

import pytest

from server.core.caller_regex import PatternTooLargeError, compile_caller_regex
from server.core.errors import ValidationError


@pytest.mark.parametrize(
    "pattern",
    [
        "reversed(request.blueprints)|chain(request.blueprints|request.blueprints",
        "reversed(request.blueprints)|chain([None], reversed",
    ],
)
def test_unescaped_code_punctuation_explains_recovery(pattern: str) -> None:
    with pytest.raises(ValidationError) as error:
        compile_caller_regex(pattern)
    detail = error.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED"
    assert "not a valid RE2" in detail["message"]
    assert r"\( matches a literal opening parenthesis" in detail["message"]
    assert "no backreferences or lookaround" in detail["message"]


def test_escaped_code_alternatives_keep_regex_semantics() -> None:
    pattern = compile_caller_regex(r"reversed\(request\.blueprints\)|chain\(\[None\], reversed")
    assert pattern.search("for bp in reversed(request.blueprints):")
    assert pattern.search("for bp in chain([None], reversed(request.blueprints)):")
    assert not pattern.search("for bp in request.blueprints:")


@pytest.mark.parametrize(
    ("pattern", "reason", "position", "refused"),
    [
        ("(?<=a)b", "invalid perl operator: (?<=", 0, "(?<="),
        ("a)", "unexpected ): a)", 0, "a)"),
        (r"x(a)\1", r"invalid escape sequence: \1", 4, r"\1"),
    ],
)
def test_a_refusal_names_the_fragment_and_its_position(
    pattern: str, reason: str, position: int, refused: str
) -> None:
    with pytest.raises(ValidationError) as error:
        compile_caller_regex(pattern)
    detail = error.value.to_detail()
    assert (detail["position"], detail["refused"]) == (position, refused)
    assert detail["message"] == (
        f"pattern is not a valid RE2 regular expression ({reason}); escape literal punctuation "
        r"(for example, \( matches a literal opening parenthesis), or correct the regex "
        "syntax; RE2 has no backreferences or lookaround"
    )


def test_a_refusal_without_a_fragment_names_no_position() -> None:
    with pytest.raises(PatternTooLargeError) as error:
        compile_caller_regex(r"\pL{1000}", max_mem=1 << 16)
    detail = error.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED"
    assert "(pattern too large - compile failed)" in detail["message"]
    assert "position" not in detail and "refused" not in detail


def test_a_pattern_quoting_the_memory_bounds_words_is_no_memory_refusal() -> None:
    with pytest.raises(ValidationError) as error:
        compile_caller_regex("(pattern too large - compile failed")
    assert type(error.value) is ValidationError
    assert error.value.extra == {"refused": "(pattern too large - compile failed", "position": 0}


def test_a_lone_surrogate_is_refused_at_its_position_and_never_quoted() -> None:
    # JSON can carry one, RE2's UTF-8 cannot hold it, and a 422 that quoted it could not
    # be encoded either.
    with pytest.raises(ValidationError) as error:
        compile_caller_regex("ab\ud800c")
    assert type(error.value) is ValidationError
    assert error.value.extra == {"position": 2}
    assert error.value.message == (
        "pattern holds a lone surrogate (half of a UTF-16 pair, which UTF-8 cannot encode)"
    )
