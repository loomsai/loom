"""The files of each local embedding model and local reranker, pinned to one Hugging Face
revision of the export fastembed downloads for it and checked by sha256, so every install
of a release embeds and reranks with the same weights.

`model_dir` returns a model's checked directory, fetching what is missing at the
pinned revision; `tokenizer_dir` checks and fetches only an embedder's tokenizer files.
The image fetches the default embedding model and the default reranker at build time
(`python -m server.embedding.local_models fetch bge-small` and `fetch-reranker
jina-v1-tiny`), so a server started with no network still has them; a file whose hash does
not match is refused, never loaded, and a pinned input limit its tokenizer files do not
state fails the build. Any other alias is fetched on first use, or ahead of it with
`fetch <alias>` or `fetch-reranker <alias>` (a server with no network).
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from server.core import gcra, hosts
from server.core.errors import EgressRefused
from server.settings import settings
from server.settings.catalog import LOCAL_EMBEDDING_MODELS, LOCAL_RERANK_MODELS, url_host


@dataclass(frozen=True)
class PinnedModel:
    # The revision of the export fastembed downloads for the model (`_source`).
    revision: str
    # file name -> sha256
    files: dict[str, str]
    # The most tokens one input may hold, special tokens included: the length its files
    # state the runtime truncates at (`stated_input_limit`), which `fetch` checks.
    max_input_tokens: int


# The files the tokenizer is read from: enough to count an input's tokens without the
# weights.
TOKENIZER_FILES = (
    "config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
)


# Each alias of LOOM_EMBEDDING_MODEL=local:<alias> (`LOCAL_EMBEDDING_MODELS`). The
# tokenizer files are what fastembed reads beside the ONNX model. A new revision is a
# new embedding space: it lands as a new alias, never as an edit to a pin here.
PINNED: dict[str, PinnedModel] = {
    "bge-small": PinnedModel(
        revision="aa8f8b060edb00e03bfdd08813a2949946c8ba55",
        files={
            "model_optimized.onnx": (
                "51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431"
            ),
            "config.json": "13582bcf2effc85b7bf3d3f5532e686bc1c9ce86bb009d10f0ec33cbe92299dd",
            "special_tokens_map.json": (
                "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a"
            ),
            "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
            "tokenizer_config.json": (
                "0b29c7bfc889e53b36d9dd3e686dd4300f6525110eaa98c76a5dafceb2029f53"
            ),
        },
        max_input_tokens=512,
    ),
    "bge-base": PinnedModel(
        revision="199291fdd1aa89faf9c20b722dc72ad5e17aa0d0",
        files={
            "model_optimized.onnx": (
                "4e556722bc4f65716c544c8a931f1e90fb3f866e5741fd93a96f051d673339c7"
            ),
            "config.json": "86f84a5285de7f1ee673f712387219ef1e261ec27dcd870e793a80f9da1aaa3b",
            "special_tokens_map.json": (
                "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a"
            ),
            "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
            "tokenizer_config.json": (
                "0b29c7bfc889e53b36d9dd3e686dd4300f6525110eaa98c76a5dafceb2029f53"
            ),
        },
        max_input_tokens=512,
    ),
    "minilm": PinnedModel(
        revision="d13954661f83248295ba75c1ed411eef3b7b936e",
        files={
            "model.onnx": "bbd7b466f6d58e646fdc2bd5fd67b2f5e93c0b687011bd4548c420f7bd46f0c5",
            "config.json": "1b4d8e2a3988377ed8b519a31d8d31025a25f1c5f8606998e8014111438efcd7",
            "special_tokens_map.json": (
                "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a"
            ),
            "tokenizer.json": "851ca67100d372ca3ae031a6abd168f53489eebfd7d89523f35c5c9b4d372c3c",
            "tokenizer_config.json": (
                "abda01c8c14c5151ae498aceb30db406d6b91242c394fd88d3b6fd5a63a101e6"
            ),
        },
        max_input_tokens=256,
    ),
}

# Each alias of the rerank choice `builtin:local:<alias>` (`LOCAL_RERANK_MODELS`), pinned
# as the embedders are; a new revision lands as a new alias. A reranker is pinned only when
# its card's license allows redistribution and commercial use and the card names no training
# data whose terms forbid commercial use, such as MS MARCO, whose terms allow non-commercial
# research only.
PINNED_RERANKERS: dict[str, PinnedModel] = {
    "jina-v1-tiny": PinnedModel(
        revision="aca45de6945b5dc6399abcd2a9c55ded5dc9111f",
        files={
            "onnx/model.onnx": "e0e743251c7566e2b1e4f5ad091c681a700d7d7a3d85541ea56ca3acf43d1afa",
            "config.json": "dc70646aa6c9e75e3c513cc9c037f35ad54308001c3961d45c0f69749bcfb022",
            "special_tokens_map.json": (
                "06e405a36dfe4b9604f484f6a1e619af1a7f7d09e34a8555eb0b77b66318067f"
            ),
            "tokenizer.json": "0046da43cc8c424b317f56b092b0512aaaa65c4f925d2f16af9d9eeb4d0ef902",
            "tokenizer_config.json": (
                "d291c6652d96d56ffdbcf1ea19d9bae5ed79003f7648c627e725a619227ce8fa"
            ),
        },
        max_input_tokens=512,
    ),
    "jina-v1-turbo": PinnedModel(
        revision="b8c14f4e723d9e0aab4732a7b7b93741eeeb77c2",
        files={
            "onnx/model.onnx": "c1296c66c119de645fa9cdee536d8637740efe85224cfa270281e50f213aa565",
            "config.json": "e050ff6a15ae9295e84882fa0e98051bd8754856cd5201395ebf00ce9f2d609b",
            "special_tokens_map.json": (
                "06e405a36dfe4b9604f484f6a1e619af1a7f7d09e34a8555eb0b77b66318067f"
            ),
            "tokenizer.json": "0046da43cc8c424b317f56b092b0512aaaa65c4f925d2f16af9d9eeb4d0ef902",
            "tokenizer_config.json": (
                "d291c6652d96d56ffdbcf1ea19d9bae5ed79003f7648c627e725a619227ce8fa"
            ),
        },
        max_input_tokens=512,
    ),
}


def _embedder_listing() -> list[dict[str, Any]]:
    from fastembed import TextEmbedding

    listed: list[dict[str, Any]] = TextEmbedding.list_supported_models()
    return listed


def _reranker_listing() -> list[dict[str, Any]]:
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    listed: list[dict[str, Any]] = TextCrossEncoder.list_supported_models()
    return listed


@dataclass(frozen=True)
class Family:
    """One kind of local model: its pins, fastembed's name for each alias, the fastembed
    listing that describes them and where under LOOM_LOCAL_EMBEDDING_MODEL_DIR their
    files live."""

    label: str
    pins: dict[str, PinnedModel]
    names: Mapping[str, str]
    listing: Callable[[], list[dict[str, Any]]]
    subdir: str


# Embedders keep the top of the directory, as the image lays it out (`/models/<alias>`).
EMBEDDERS = Family(
    "local",
    PINNED,
    {alias: model for alias, (model, _) in LOCAL_EMBEDDING_MODELS.items()},
    _embedder_listing,
    "",
)
RERANKERS = Family(
    "builtin:local", PINNED_RERANKERS, LOCAL_RERANK_MODELS, _reranker_listing, "rerank"
)
FAMILIES = (EMBEDDERS, RERANKERS)


_DOWNLOAD_TIMEOUT_S = 120  # not a setting: bounds one read of a stalled download
# not a setting: the requests for one file a busy host may answer 429 or 503 (image builds
# share addresses)
_FETCH_ATTEMPTS = 3
_RETRY_PAUSE_MAX_S = 10.0  # not a setting: the longest pause between those requests


class _EgressChecked(urllib.request.BaseHandler):
    """Runs the outbound host check on each request the download sends, the first and
    each redirect's: a `resolve/` URL redirects to a file host on another domain."""

    def https_request(self, req: urllib.request.Request) -> urllib.request.Request:
        if refused := hosts.egress_check(url_host(req.full_url)):
            raise EgressRefused(refused)
        return req

    http_request = https_request


_OPENER = urllib.request.build_opener(_EgressChecked)


def _open(url: str) -> Any:
    """`url`'s response, asked for again after a 429 or 503, `_FETCH_ATTEMPTS` requests in
    all: after its Retry-After (`gcra.parse_headers`), at most `_RETRY_PAUSE_MAX_S`, else 1 s
    and then 2 s. Any other error is raised at once."""
    attempt = 1
    while True:
        try:
            return _OPENER.open(url, timeout=_DOWNLOAD_TIMEOUT_S)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or attempt >= _FETCH_ATTEMPTS:
                raise
            headers = dict(e.headers.items()) if e.headers is not None else {}
            told = gcra.parse_headers(e.code, headers, now=time.time()).retry_after_s
            e.close()
        time.sleep(min(_RETRY_PAUSE_MAX_S, told if told is not None else 2.0 ** (attempt - 1)))
        attempt += 1


class ModelFileMismatch(RuntimeError):
    """A model file is not the pinned one, or is missing from the pins."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _described(alias: str, family: Family = EMBEDDERS) -> dict[str, Any]:
    """fastembed's description of the alias's model: its source and its files."""
    model = family.names[alias]
    for described in family.listing():
        if described["model"] == model:
            return described
    raise LookupError(f"fastembed does not list {model} ({family.label}:{alias})")


def _source(alias: str, family: Family = EMBEDDERS) -> str:
    """The Hugging Face repository fastembed downloads the alias's model from."""
    return str(_described(alias, family)["sources"]["hf"])


def check_listing() -> None:
    """Every alias's pins, embedders' and rerankers', name the model files fastembed's
    description lists for it (its ONNX file and the files beside it), so an upgrade that
    changes those fails the image build. The tokenizer files are checked by `fetch`
    loading the model."""
    for family in FAMILIES:
        for alias, model in family.pins.items():
            described = _described(alias, family)
            needed = {described["model_file"], *described["additional_files"]}
            if not needed <= set(model.files):
                missing = sorted(needed - set(model.files))
                raise ModelFileMismatch(f"{family.label}:{alias} pins no {missing}")


def _fetch(repo: str, model: PinnedModel, name: str, dest: Path, staging: Path | None) -> None:
    """Download one file at the pinned revision; it lands only once its hash matches. A
    name may hold a directory (`onnx/model.onnx`), made as needed. Its URL and each
    redirect's pass the outbound host check first (`_EgressChecked`); a busy host's 429 or
    503 is asked again (`_open`)."""
    url = f"https://huggingface.co/{repo}/resolve/{model.revision}/{name}"
    digest = hashlib.sha256()
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Named so a fetch killed mid-download leaves a file plainly not the model.
    tmp = tempfile.NamedTemporaryFile(
        dir=staging or dest.parent, prefix=f".{dest.name}.", suffix=".partial", delete=False
    )
    partial = Path(tmp.name)
    try:
        with tmp, _open(url) as resp:
            for block in iter(lambda: resp.read(1 << 20), b""):
                digest.update(block)
                tmp.write(block)
        if digest.hexdigest() != model.files[name]:
            raise ModelFileMismatch(f"{url} is not the pinned file (sha256 differs)")
        partial.chmod(0o644)  # a temp file is the owner's alone
        partial.replace(dest)
    except BaseException:
        # Windows needs the file closed before it can be removed.
        partial.unlink(missing_ok=True)
        raise


def pinned_dir(alias: str, family: Family = EMBEDDERS) -> Path:
    """Where `alias`'s files are kept: its pinned revision's directory under
    `local_embedding_model_dir` (in `family`'s subdirectory), checked or not."""
    root = Path(settings.local_embedding_model_dir).expanduser() / family.subdir
    return root / alias / family.pins[alias].revision


def _checked(
    alias: str, names: Iterable[str], family: Family = EMBEDDERS, staging: Path | None = None
) -> Path:
    """The directory of `alias`'s files with `names` checked, fetching any that are missing.
    Raises ModelFileMismatch for a file, on disk or fetched, that is not the pinned one."""
    model = family.pins[alias]
    where = pinned_dir(alias, family)
    where.mkdir(parents=True, exist_ok=True)
    for name in names:
        path = where / name
        if not path.exists():
            _fetch(_source(alias, family), model, name, path, staging)
        elif _sha256(path) != model.files[name]:
            raise ModelFileMismatch(f"{path} is not the pinned file of {alias} (sha256 differs)")
    return where


def model_dir(alias: str, family: Family = EMBEDDERS, *, staging: Path | None = None) -> Path:
    """The checked directory of every one of `alias`'s files."""
    return _checked(alias, family.pins[alias].files, family, staging)


def tokenizer_dir(alias: str) -> Path:
    """The checked directory of embedder `alias`'s tokenizer files (`TOKENIZER_FILES`)."""
    return _checked(alias, TOKENIZER_FILES)


def stated_input_limit(where: Path) -> int:
    """The input length the files in `where` state, the one the runtime truncates at: the
    least of the tokenizer's `model_max_length` and `max_length` and the model's
    `max_position_embeddings`, of those present."""
    tokenizer = json.loads((where / "tokenizer_config.json").read_text())
    config = json.loads((where / "config.json").read_text())
    stated = [
        *(tokenizer[k] for k in ("model_max_length", "max_length") if k in tokenizer),
        *(config[k] for k in ("max_position_embeddings",) if k in config),
    ]
    return min(int(n) for n in stated)


def check_input_limit(alias: str, where: Path, family: Family = EMBEDDERS) -> None:
    """Raises ModelFileMismatch when `alias`'s pinned input limit is not what its files
    state."""
    pinned, read = family.pins[alias].max_input_tokens, stated_input_limit(where)
    if pinned != read:
        raise ModelFileMismatch(
            f"{family.label}:{alias} pins max_input_tokens {pinned}; its files state {read}"
        )


def _embeds(alias: str, where: Path) -> None:
    """Load the files in `where` as the server does and embed one sentence."""
    from fastembed import TextEmbedding

    hf_id, dim = LOCAL_EMBEDDING_MODELS[alias]
    # The cache directory is named as in `local.LocalEmbedder`.
    model = TextEmbedding(model_name=hf_id, specific_model_path=str(where), cache_dir=str(where))
    (vector,) = list(model.embed(["The image carries this model."]))
    if len(vector) != dim:
        raise ModelFileMismatch(f"local:{alias} embeds {len(vector)} dimensions, not {dim}")


def _reranks(alias: str, where: Path) -> None:
    """Load the files in `where` and score two passages through the server's own calls,
    as a server on this host's thread count would (the image build runs it on the build
    host's, not a pod's); the one that answers the query must score first."""
    # imported here: the reranker imports this module
    from server.embedding import local_rerank
    from server.embedding.local import onnx_threads

    threads = onnx_threads()
    model = local_rerank.load_model(alias, where, threads)
    query = "Which file does the image carry?"
    answer, other = "The image carries this model file.", "Rain is forecast for Tuesday."
    batch = local_rerank.batch_for(threads)
    scores = local_rerank.score(model, query, [other, answer], batch)
    if len(scores) != 2 or not scores[1] > scores[0]:
        raise ModelFileMismatch(f"builtin:local:{alias} does not rank the answer first: {scores}")


_CHECKS: dict[str, tuple[Family, Callable[[str, Path], None]]] = {
    "fetch": (EMBEDDERS, _embeds),
    "fetch-reranker": (RERANKERS, _reranks),
}


def main(argv: list[str], *, staging: Path | None = None) -> int:
    """`fetch <alias>...` (embedders) or `fetch-reranker <alias>...` (rerankers): check every
    alias's pins against fastembed, then fetch, check and load each model named, check its
    pinned input limit against its files and run it once, as the image build does."""
    if len(argv) < 2 or argv[0] not in _CHECKS:
        print(
            "usage: python -m server.embedding.local_models fetch|fetch-reranker <alias>...",
            file=sys.stderr,
        )
        return 2
    family, runs = _CHECKS[argv[0]]
    check_listing()
    for alias in argv[1:]:
        if alias not in family.pins:
            print(f"unknown {family.label} alias {alias!r}: {sorted(family.pins)}", file=sys.stderr)
            return 2
        where = model_dir(alias, family, staging=staging)
        check_input_limit(alias, where, family)
        runs(alias, where)
        print(where)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
