"""The local embedding models' and local rerankers' files: pinned by revision and sha256,
fetched at the pin, and refused when what is on disk is not the pinned file."""

from __future__ import annotations

import dataclasses
import email.message
import hashlib
import io
import json
import os
import sys
import tempfile
import types
import urllib.error
from pathlib import Path

import pytest

from server.embedding import local_models
from server.embedding.local_models import (
    PINNED,
    PINNED_RERANKERS,
    RERANKERS,
    ModelFileMismatch,
    PinnedModel,
)
from server.settings import settings
from server.settings.catalog import (
    LOCAL_EMBEDDING_MODELS,
    LOCAL_RERANK_MODELS,
    fastembed_installed,
)
from tests.unit.clock_fake import ManualClock

_BODY = {"model.onnx": b"weights", "tokenizer.json": b"{}"}
_TOY = PinnedModel(
    revision="r1",
    files={name: hashlib.sha256(body).hexdigest() for name, body in _BODY.items()},
    max_input_tokens=512,
)


@pytest.fixture
def toy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A pinned toy model under tmp_path; returns the URLs fetched."""
    fetched: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        fetched.append(url)
        return io.BytesIO(_BODY[url.rsplit("/", 1)[1]])

    monkeypatch.setitem(PINNED, "toy", _TOY)
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/toy")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    return fetched


def test_every_local_alias_is_pinned_to_a_commit_and_file_hashes() -> None:
    assert set(PINNED) == set(LOCAL_EMBEDDING_MODELS)
    assert set(PINNED_RERANKERS) == set(LOCAL_RERANK_MODELS)
    for model in [*PINNED.values(), *PINNED_RERANKERS.values()]:
        assert len(model.revision) == 40 and all(len(sha) == 64 for sha in model.files.values())


def test_fastembed_knows_each_alias_source_and_files() -> None:
    """Also checked by the image build (`fetch`), where fastembed is installed."""
    pytest.importorskip("fastembed")
    local_models.check_listing()
    assert all("/" in local_models._source(alias) for alias in PINNED)
    assert all("/" in local_models._source(alias, RERANKERS) for alias in PINNED_RERANKERS)


@pytest.mark.parametrize("family", local_models.FAMILIES, ids=lambda f: f.label)
def test_a_file_fastembed_loads_but_the_pins_lack_is_refused(
    monkeypatch: pytest.MonkeyPatch, family: local_models.Family
) -> None:
    listing = {"model_file": "model.onnx", "additional_files": ["model.onnx_data"]}
    monkeypatch.setattr(
        local_models, "FAMILIES", (dataclasses.replace(family, pins={"toy": _TOY}),)
    )
    monkeypatch.setattr(local_models, "_described", lambda alias, family=None: listing)
    with pytest.raises(ModelFileMismatch, match=f"{family.label}:toy pins no .*model.onnx_data"):
        local_models.check_listing()


def test_missing_files_are_fetched_at_the_pinned_revision(toy: list[str], tmp_path: Path) -> None:
    where = local_models.model_dir("toy")
    assert where == tmp_path / "toy" / "r1"
    assert sorted(toy) == [
        "https://huggingface.co/org/toy/resolve/r1/model.onnx",
        "https://huggingface.co/org/toy/resolve/r1/tokenizer.json",
    ]
    assert (where / "model.onnx").read_bytes() == b"weights"
    local_models.model_dir("toy")
    assert len(toy) == 2  # checked on disk, not fetched again


def test_a_fetched_file_that_is_not_the_pinned_one_never_lands(
    toy: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(_BODY, "model.onnx", b"other weights")
    with pytest.raises(ModelFileMismatch):
        local_models.model_dir("toy")
    assert list((tmp_path / "toy" / "r1").iterdir()) == []  # nor its temp file


def test_service_download_stages_only_unverified_bytes(
    toy: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "download"
    staging.mkdir()

    def observe(url: str, timeout: float) -> io.BytesIO:
        assert len(list(staging.glob("*.partial"))) == 1
        return io.BytesIO(_BODY[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(local_models._OPENER, "open", observe)
    where = local_models.model_dir("toy", staging=staging)
    assert (where / "model.onnx").read_bytes() == b"weights"
    assert not list(staging.iterdir())


def test_a_download_cut_off_leaves_nothing_behind(
    toy: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class CutOff(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise ConnectionResetError("cut off")

    monkeypatch.setattr(local_models._OPENER, "open", lambda url, timeout: CutOff())
    with pytest.raises(ConnectionResetError):
        local_models.model_dir("toy")
    assert list((tmp_path / "toy" / "r1").iterdir()) == []


def _status(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://huggingface.co/", code, "status", headers, None)


# The answers queued for each file before its body, and the pauses between them.
_Answers = tuple[dict[str, list[urllib.error.HTTPError]], ManualClock]


@pytest.fixture
def answers(toy: list[str], monkeypatch: pytest.MonkeyPatch) -> _Answers:
    """`model.onnx`'s answers before its file, an error each (raised in order), the
    requests in `toy`, and the pauses between them on a manual clock."""
    queued: dict[str, list[urllib.error.HTTPError]] = {"model.onnx": []}
    clock = ManualClock()

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        toy.append(url)
        name = url.rsplit("/", 1)[1]
        if queued.get(name):
            raise queued[name].pop(0)
        return io.BytesIO(_BODY[name])

    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    monkeypatch.setattr(local_models.time, "sleep", clock.sleep)
    return queued, clock


def test_a_busy_host_is_asked_again_after_its_retry_after(
    toy: list[str], answers: _Answers
) -> None:
    queued, clock = answers
    queued["model.onnx"] = [_status(429, "3"), _status(503)]
    where = local_models.model_dir("toy")
    assert (where / "model.onnx").read_bytes() == b"weights"  # checked by its sha256
    assert sum(u.endswith("/model.onnx") for u in toy) == 3
    assert clock.sleeps == [3.0, 2.0]  # its Retry-After, then the backoff's second pause


def test_a_host_busy_every_time_is_asked_a_bounded_number_of_times(
    toy: list[str], answers: _Answers, tmp_path: Path
) -> None:
    queued, clock = answers
    queued["model.onnx"] = [_status(429, "600") for _ in range(5)]
    with pytest.raises(urllib.error.HTTPError, match="429"):
        local_models.model_dir("toy")
    assert sum(u.endswith("/model.onnx") for u in toy) == local_models._FETCH_ATTEMPTS
    assert clock.sleeps == [local_models._RETRY_PAUSE_MAX_S] * 2  # the Retry-After, capped
    assert not (tmp_path / "toy" / "r1" / "model.onnx").exists()


def test_any_other_status_is_raised_at_once(toy: list[str], answers: _Answers) -> None:
    queued, clock = answers
    queued["model.onnx"] = [_status(404), _status(404)]
    with pytest.raises(urllib.error.HTTPError, match="404"):
        local_models.model_dir("toy")
    assert sum(u.endswith("/model.onnx") for u in toy) == 1 and clock.sleeps == []


def test_a_changed_file_on_disk_is_refused(toy: list[str], tmp_path: Path) -> None:
    where = local_models.model_dir("toy")
    (where / "model.onnx").write_bytes(b"tampered")
    with pytest.raises(ModelFileMismatch, match="model.onnx"):
        local_models.model_dir("toy")


_TOKENIZER_BODY = {
    "model.onnx": b"weights",
    "config.json": json.dumps({"max_position_embeddings": 512}).encode(),
    "special_tokens_map.json": b"{}",
    "tokenizer.json": b"{}",
    "tokenizer_config.json": json.dumps({"model_max_length": 512}).encode(),
}


def _pinned(body: dict[str, bytes], limit: int = 512) -> PinnedModel:
    files = {name: hashlib.sha256(data).hexdigest() for name, data in body.items()}
    return PinnedModel(revision="r2", files=files, max_input_tokens=limit)


@pytest.fixture
def toy_tokenizer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A pinned toy model with tokenizer files; returns the file names fetched."""
    fetched: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        name = url.rsplit("/", 1)[1]
        fetched.append(name)
        return io.BytesIO(_TOKENIZER_BODY[name])

    monkeypatch.setitem(PINNED, "toy", _pinned(_TOKENIZER_BODY))
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/toy")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    return fetched


def test_every_pin_carries_the_tokenizer_files() -> None:
    """fastembed reads them beside the ONNX file, a reranker's as an embedder's."""
    pins = [*PINNED.values(), *PINNED_RERANKERS.values()]
    assert all(set(local_models.TOKENIZER_FILES) <= set(m.files) for m in pins)


def test_the_tokenizer_directory_fetches_only_the_tokenizer_files(
    toy_tokenizer: list[str], tmp_path: Path
) -> None:
    where = local_models.tokenizer_dir("toy")
    assert where == tmp_path / "toy" / "r2"
    assert sorted(toy_tokenizer) == sorted(local_models.TOKENIZER_FILES)
    assert not (where / "model.onnx").exists()


def test_the_stated_limit_is_the_least_the_files_state(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(json.dumps({"max_position_embeddings": 512}))
    (tmp_path / "tokenizer_config.json").write_text(json.dumps({"model_max_length": 256}))
    assert local_models.stated_input_limit(tmp_path) == 256
    (tmp_path / "tokenizer_config.json").write_text(
        json.dumps({"model_max_length": 10**30, "max_length": 384})
    )
    assert local_models.stated_input_limit(tmp_path) == 384


def test_fetch_refuses_a_pin_its_files_do_not_state(
    toy_tokenizer: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    stated_256 = {
        **_TOKENIZER_BODY,
        "tokenizer_config.json": json.dumps({"model_max_length": 256}).encode(),
    }
    monkeypatch.setitem(
        _TOKENIZER_BODY, "tokenizer_config.json", stated_256["tokenizer_config.json"]
    )
    monkeypatch.setitem(PINNED, "toy", _pinned(stated_256, limit=512))
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    monkeypatch.setitem(
        local_models._CHECKS, "fetch", (local_models.EMBEDDERS, lambda alias, where: None)
    )
    with pytest.raises(ModelFileMismatch, match="pins max_input_tokens 512; its files state 256"):
        local_models.main(["fetch", "toy"])


_RERANKER_BODY = {**_TOKENIZER_BODY, "onnx/model.onnx": b"cross-encoder weights"}
del _RERANKER_BODY["model.onnx"]


@pytest.fixture
def toy_reranker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A pinned toy reranker whose ONNX file sits in a directory; returns the paths fetched."""
    fetched: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        name = url.split("/resolve/r2/", 1)[1]
        fetched.append(name)
        return io.BytesIO(_RERANKER_BODY[name])

    monkeypatch.setitem(PINNED_RERANKERS, "toy", _pinned(_RERANKER_BODY))
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/toy")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    return fetched


def test_a_rerankers_files_land_apart_from_the_embedders_with_their_directories(
    toy_reranker: list[str], tmp_path: Path
) -> None:
    where = local_models.model_dir("toy", RERANKERS)
    assert where == tmp_path / "rerank" / "toy" / "r2"
    assert "onnx/model.onnx" in toy_reranker
    assert (where / "onnx" / "model.onnx").read_bytes() == b"cross-encoder weights"
    assert not list((where / "onnx").glob(".*partial"))
    local_models.model_dir("toy", RERANKERS)
    assert len(toy_reranker) == len(_RERANKER_BODY)  # checked on disk, not fetched again


def test_fetch_reranker_checks_and_runs_each_reranker_named(
    toy_reranker: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    monkeypatch.setitem(
        local_models._CHECKS,
        "fetch-reranker",
        (RERANKERS, lambda alias, where: ran.append(alias)),
    )
    assert local_models.main(["fetch-reranker", "toy"]) == 0
    assert ran == ["toy"]
    assert capsys.readouterr().out.strip().endswith("rerank/toy/r2")


def test_fetch_reranker_refuses_an_alias_that_is_not_pinned(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    assert local_models.main(["fetch-reranker", "bge-small"]) == 2
    assert "jina-v1-tiny" in capsys.readouterr().err


def test_the_embedder_check_names_the_models_directory_as_the_librarys_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Left to choose, fastembed makes a cache directory under the temporary directory,
    also for a model it only reads."""
    made: list[dict[str, str]] = []
    hf_id, dim = LOCAL_EMBEDDING_MODELS["bge-small"]

    class Embedding:
        def __init__(self, model_name: str, **paths: str) -> None:
            assert model_name == hf_id
            made.append(paths)

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.0] * dim for _ in texts]

    fastembed = types.ModuleType("fastembed")
    fastembed.TextEmbedding = Embedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fastembed)
    local_models._embeds("bge-small", tmp_path)
    assert made == [{"specific_model_path": str(tmp_path), "cache_dir": str(tmp_path)}]


@pytest.mark.local_model
async def test_a_model_built_from_its_directory_leaves_no_cache_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the library itself, which settles its cache directory before it looks for the
    model's files: none is here, so each of the three loads fails after that."""
    if not fastembed_installed():
        why = "the local embedder's libraries are not installed (the local-embedder extra)"
        if os.environ.get("LOOM_TEST_REQUIRE_LOCAL_MODEL") == "1":
            pytest.fail(why)
        pytest.skip(why)
    from server.embedding import local_rerank
    from server.embedding.local import LocalEmbedder

    temporary, where = tmp_path / "tmp", tmp_path / "model"
    temporary.mkdir()
    where.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    monkeypatch.setattr(local_models, "model_dir", lambda alias, family=None: where)
    embedder = LocalEmbedder("local")
    monkeypatch.setattr(embedder, "_tokenizer", lambda: None)
    with pytest.raises(Exception, match="NO_SUCHFILE"):
        await embedder._ensure_loaded()
    with pytest.raises(Exception, match="NO_SUCHFILE"):
        local_rerank.load_model(sorted(PINNED_RERANKERS)[0], where, 1)
    with pytest.raises(Exception, match="NO_SUCHFILE"):
        local_models._embeds(sorted(PINNED)[0], where)
    assert list(temporary.iterdir()) == [] and list(where.iterdir()) == []


class _CrossEncoder:
    """Stands in for fastembed's TextCrossEncoder: records how it is built and the batch
    size of each call, and scores a passage 1 when it names the model file."""

    made: list[dict[str, object]] = []
    batch_sizes: list[int] = []

    def __init__(
        self, model_name: str, specific_model_path: str, cache_dir: str, threads: int
    ) -> None:
        _CrossEncoder.made.append(
            {
                "model_name": model_name,
                "path": specific_model_path,
                "cache": cache_dir,
                "threads": threads,
            }
        )

    def rerank(self, query: str, documents: list[str], batch_size: int = 64) -> list[float]:
        _CrossEncoder.batch_sizes.append(batch_size)
        return [float("model file" in d) for d in documents]


@pytest.mark.parametrize(("threads", "batch"), [(4, 1), (8, 4)])
def test_fetch_reranker_scores_as_a_server_on_the_hosts_threads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, threads: int, batch: int
) -> None:
    """Built on the host's ONNX threads and scored in the batches a server on as many
    threads runs (`local_rerank.batch_for`): a pair at a time on four, four on eight."""
    cross = types.ModuleType("fastembed.rerank.cross_encoder")
    cross.TextCrossEncoder = _CrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", types.ModuleType("fastembed"))
    monkeypatch.setitem(sys.modules, "fastembed.rerank", types.ModuleType("fastembed.rerank"))
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", cross)
    monkeypatch.setattr("server.embedding.local.onnx_threads", lambda: threads)
    monkeypatch.setattr(_CrossEncoder, "made", [])
    monkeypatch.setattr(_CrossEncoder, "batch_sizes", [])
    local_models._reranks("jina-v1-tiny", tmp_path)
    assert _CrossEncoder.made == [
        {
            "model_name": LOCAL_RERANK_MODELS["jina-v1-tiny"],
            "path": str(tmp_path),
            "cache": str(tmp_path),
            "threads": threads,
        }
    ]
    assert _CrossEncoder.batch_sizes == [batch]
