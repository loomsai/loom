"""A refused embedding credential stubs the batch at once and stops `loom code backfill --embed`
before it starts."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from server.cli.code_backfill import _refused_credential
from server.code.app.index import ingest
from server.llm import customer


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.test/v1/embeddings")
    body = {
        "error": {"code": "invalid_api_key", "message": "Incorrect API key provided: sk-ab**cd"}
    }
    return httpx.HTTPStatusError(
        f"{code} from openai:embeddings: code=invalid_api_key msg=Incorrect API key provided: sk-ab**cd",
        request=request,
        response=httpx.Response(code, request=request, json=body),
    )


def _gemini_bad_key() -> httpx.HTTPStatusError:
    """Gemini's answer to a key it does not accept: a 400 whose ErrorInfo reason names it."""
    request = httpx.Request("POST", "https://provider.test/v1beta/models/m:embedContent")
    message = "API key not valid. Please pass a valid API key."
    info = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}
    body = {
        "error": {"code": 400, "message": message, "status": "INVALID_ARGUMENT", "details": [info]}
    }
    return httpx.HTTPStatusError(
        f"400 Bad Request from gemini:embeddings: code=400 msg={message}",
        request=request,
        response=httpx.Response(400, request=request, json=body),
    )


def _google_400(error: dict[str, object]) -> httpx.HTTPStatusError:
    """A Google-shaped 400 raised as the compatible embedder raises it (`raise_for_status`),
    whose text reads like a too-long rejection to the shrinking loop."""
    request = httpx.Request("POST", "https://provider.test/v1beta/openai/embeddings")
    response = httpx.Response(400, request=request, json={"error": error})
    text = f"Client error '400 Bad Request' for url '{request.url}'"
    return httpx.HTTPStatusError(text, request=request, response=response)


_ARGUMENT = {"code": 400, "status": "INVALID_ARGUMENT"}


def _gemini_compatible_bad_key() -> httpx.HTTPStatusError:
    """The answer of Gemini's OpenAI-compatible endpoint to a key it does not accept: a 400
    with no ErrorInfo, only the status and a message asking for a valid key."""
    return _google_400({**_ARGUMENT, "message": "Please pass a valid API key"})


_REASON = "API_KEY_INVALID"
_REFUSED = f"HTTP 400 {_REASON}"


@pytest.mark.parametrize(
    ("error", "label"),
    [
        pytest.param(_gemini_bad_key(), _REFUSED, id="native"),
        pytest.param(_gemini_compatible_bad_key(), _REFUSED, id="compatible"),
        # the native reason alone, whatever the message says
        pytest.param(
            _google_400(
                {"code": 400, "message": "Invalid credentials", "details": [{"reason": _REASON}]}
            ),
            _REFUSED,
            id="reason-only",
        ),
        pytest.param(
            _google_400(
                {**_ARGUMENT, "message": "API Key not found. Please pass a valid API key."}
            ),
            _REFUSED,
            id="not-found",
        ),
        # the native API's words for an expired key, should the compatible endpoint pass them on
        pytest.param(
            _google_400({**_ARGUMENT, "message": "API key expired. Please renew the API key."}),
            _REFUSED,
            id="expired",
        ),
        pytest.param(
            _google_400({"code": "context_length_exceeded", "message": "too long"}),
            "",
            id="too-long",
        ),
        pytest.param(
            _google_400({"code": 400, "details": [{"reason": "API_KEY_SERVICE_BLOCKED_X"}]}),
            "",
            id="another-reason",
        ),
        pytest.param(_google_400({**_ARGUMENT, "message": "Invalid input"}), "", id="argument"),
        # another provider's 400 about a missing key: not Gemini's status, not a refused key
        pytest.param(
            _google_400({"code": "invalid_request_error", "message": "API key is required"}),
            "",
            id="no-google-status",
        ),
        # a message about an input that names a key, not about the key
        pytest.param(
            _google_400({**_ARGUMENT, "message": "Invalid value at 'input': API key"}),
            "",
            id="quoted-key",
        ),
    ],
)
def test_geminis_400_for_a_bad_key_is_a_refused_key_and_another_400_is_not(
    error: httpx.HTTPStatusError, label: str
) -> None:
    from server.clients._http_errors import refused_credentials, refused_key

    assert refused_credentials(error) == refused_key(error) == label


class _Refusing:
    model_name = "text-embedding-3-small"

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        raise self.error

    async def embed(self, text: str) -> list[float]:
        self.who = customer.attribution()
        raise self.error


def test_a_refused_credential_stubs_the_batch_without_asking_per_text() -> None:
    embedder = _Refusing(_status(401))
    res = asyncio.run(ingest._embed_texts(["a", "b", "c"], embedder))
    assert embedder.calls == 1
    assert res.vectors == {}
    assert sorted(res.failures) == [0, 1, 2]
    assert set(res.failures.values()) == {"HTTP 401 invalid_api_key"}  # no key text in a row


class _BatchFailsThenRefused(_Refusing):
    """A batch that fails before any call (a text over the model's limit), then a refused key."""

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if len(texts) > 1:
            raise RuntimeError("input exceeds the model's limit")
        raise self.error


@pytest.mark.parametrize("refused", [_gemini_bad_key, _gemini_compatible_bad_key])
def test_a_refused_key_in_the_per_text_fallback_stops_it_and_stores_no_key_text(
    refused: Callable[[], httpx.HTTPStatusError],
) -> None:
    embedder = _BatchFailsThenRefused(refused())
    res = asyncio.run(ingest._embed_texts(["x" * 600] * 3, embedder))
    assert embedder.calls == 2  # the batch, then one text: no shrinking, no further text
    assert res.failures == dict.fromkeys(range(3), _REFUSED)


def test_another_provider_error_still_falls_back_per_text() -> None:
    embedder = _Refusing(_status(500))
    res = asyncio.run(ingest._embed_texts(["a", "b"], embedder))
    assert embedder.calls == 3  # the batch, then each text
    assert sorted(res.failures) == [0, 1]


def test_in_the_bearer_mode_only_a_401_still_falls_back_per_text(monkeypatch) -> None:
    """There a 401 makes the next call read the workload token file again; a 403 is final."""
    from server.settings import settings

    monkeypatch.setattr(settings, "inference_workload_token_mode", "bearer")
    for code, calls in ((401, 3), (403, 1)):
        embedder = _Refusing(_status(code))
        asyncio.run(ingest._embed_texts(["a", "b"], embedder))
        assert embedder.calls == calls


def test_the_backfill_preflight_names_only_a_refused_credential() -> None:
    refusing = _Refusing(_status(403))
    refused = asyncio.run(_refused_credential(refusing, "acme", "code-repo"))
    assert refused == "HTTP 403 invalid_api_key"  # never the message, which quotes the key
    assert (refusing.who.org, refusing.who.namespace) == ("acme", "code-repo")  # as the run's calls
    compatible = _Refusing(_gemini_compatible_bad_key())
    assert asyncio.run(_refused_credential(compatible, "acme", "code-repo")) == _REFUSED
    for other in (_status(500), TimeoutError()):
        assert asyncio.run(_refused_credential(_Refusing(other), "acme", "code-repo")) == ""


def test_a_local_model_is_not_checked() -> None:
    local = _Refusing(_status(401))
    local.model_name = "local:bge-small"
    assert asyncio.run(_refused_credential(local, "acme", "code-repo")) == ""
    assert not hasattr(local, "who")  # no session loaded before the run sizes its streams


def test_a_body_whose_code_is_the_status_adds_nothing() -> None:
    from server.clients._http_errors import refused_credentials

    request = httpx.Request("POST", "https://provider.test/v1/embed")
    body = {"error": {"code": 403, "status": "PERMISSION_DENIED"}}
    exc = httpx.HTTPStatusError(
        "403", request=request, response=httpx.Response(403, request=request, json=body)
    )
    assert refused_credentials(exc) == "HTTP 403"
