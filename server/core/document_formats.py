"""Document formats and the format a source is read as, from what the caller says
about it: a declared format, else the file name's extension, else its media type,
else `text`. A file of a server format (a transcript upload) is converted by the
server; audio and video (`MEDIA_FORMATS`) go to a transcriber by a route of their own;
every other format (`KNOWN_FORMATS`) is sent to an extractor service. The settings
check extractor routes against these names, so they live in `core`. The server reads no
byte of the original to decide; the extractor checks the content and refuses a name that
claims another format (`format_mismatch`).

Pure and I/O-free.
"""

from __future__ import annotations

# The format of a source whose declared format, extension and media type name none.
DEFAULT_FORMAT = "text"

KNOWN_FORMATS = (
    "markdown",
    "html",
    "text",
    "sql",
    "toml",
    "pdf",
    "docx",
    "pptx",
    "xlsx",
    "csv",
    "parquet",
)

_EXTENSIONS = {
    "md": "markdown",
    "markdown": "markdown",
    "mdx": "markdown",
    "html": "html",
    "htm": "html",
    "xhtml": "html",
    "sql": "sql",
    "toml": "toml",
    "txt": "text",
    "text": "text",
    "rst": "text",
    "log": "text",
    "pdf": "pdf",
    "docx": "docx",
    "pptx": "pptx",
    "xlsx": "xlsx",
    "csv": "csv",
    "tsv": "csv",
    "parquet": "parquet",
}

# Formats the server converts itself, never sent to an extractor service.
SERVER_FORMATS = ("transcript",)
_SERVER_EXTENSIONS = {"vtt": "transcript", "transcript.json": "transcript"}
_SERVER_MEDIA_TYPES = {"text/vtt": "transcript"}
# A transcript in Loom's JSON form: a name whose last extension alone says only `json`.
TRANSCRIPT_JSON_SUFFIX = ".transcript.json"

# Audio and video: sent only to a transcriber, by a route of their own.
MEDIA_FORMATS = ("audio", "video")
_MEDIA_EXTENSIONS = {
    "mp3": "audio",
    "m4a": "audio",
    "aac": "audio",
    "oga": "audio",
    "ogg": "audio",
    "opus": "audio",
    "wav": "audio",
    "flac": "audio",
    "weba": "audio",
    "mp4": "video",
    "m4v": "video",
    "mov": "video",
    "webm": "video",
}
_MEDIA_MEDIA_TYPES = {
    "audio/mpeg": "audio",
    "audio/mp4": "audio",
    "audio/x-m4a": "audio",
    "audio/ogg": "audio",
    "audio/wav": "audio",
    "audio/webm": "audio",
    "audio/flac": "audio",
    "video/mp4": "video",
    "video/webm": "video",
    "video/quicktime": "video",
}

# Legacy binary Office formats: not supported, refused by name before any call.
_LEGACY = {"doc", "xls", "ppt"}

_MEDIA_TYPES = {
    "text/markdown": "markdown",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/plain": "text",
    "application/sql": "sql",
    "application/toml": "toml",
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "text/csv": "csv",
    "text/tab-separated-values": "csv",
    "application/vnd.apache.parquet": "parquet",
}


def names_of(fmt: str) -> tuple[list[str], list[str]]:
    """The file extensions and media types that name `fmt`, sorted."""
    extensions = _EXTENSIONS | _SERVER_EXTENSIONS | _MEDIA_EXTENSIONS
    media_types = _MEDIA_TYPES | _SERVER_MEDIA_TYPES | _MEDIA_MEDIA_TYPES
    exts = sorted(e for e, f in extensions.items() if f == fmt)
    media = sorted(m for m, f in media_types.items() if f == fmt)
    return exts, media


def legacy_extensions() -> list[str]:
    """The extensions an upload refuses by name (legacy binary Office files)."""
    return sorted(_LEGACY)


def media_type_of(media_type: str) -> str:
    """`media_type` without its parameters, lowercased: `Text/HTML; charset=x`
    is `text/html`."""
    return media_type.split(";", 1)[0].strip().lower()


def route_key(key: str) -> str:
    """An extractor route's key as routing matches it: a format name (a document's,
    `audio` or `video`) as given, a media type without its parameters and lowercased;
    '' when it is neither such a format nor a media type that names one."""
    if key in KNOWN_FORMATS or key in MEDIA_FORMATS:
        return key
    media = media_type_of(key)
    return media if routed_format_of(media) else ""


def format_of_media_type(media_type: str) -> str:
    """The format a media type names, or '' for one that names none."""
    return _MEDIA_TYPES.get(media_type_of(media_type), "")


def serves_documents(key: str) -> bool:
    """Whether a route keyed `key` (as `route_key` gives it) serves a document format:
    false for a transcriber's (`audio`, `video` or a media type that names one)."""
    return key in KNOWN_FORMATS or bool(format_of_media_type(key))


def routed_format_of(media_type: str) -> str:
    """The format a route keyed by `media_type` serves: a document's, `audio` or
    `video`; '' when it names none."""
    media = media_type_of(media_type)
    return _MEDIA_TYPES.get(media) or _MEDIA_MEDIA_TYPES.get(media, "")


def extension_of(name: str) -> str:
    """The last extension of `name`'s base name (past its last `/`), lowercased; '' for
    none."""
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def format_of(name: str, media_type: str = "", declared: str = "") -> str:
    """The format to read `name` as: the declared one, else a `.transcript.json` name's,
    else its extension's, else its media type's, a server format's name before an
    extractor's and an extractor's before a transcriber's. A declared format outside
    KNOWN_FORMATS, SERVER_FORMATS and MEDIA_FORMATS, or a legacy Office name with none
    declared, is a ValueError."""
    if declared:
        if declared not in (*KNOWN_FORMATS, *SERVER_FORMATS, *MEDIA_FORMATS):
            raise ValueError(f"unknown format {declared!r}")
        return declared
    if name.casefold().endswith(TRANSCRIPT_JSON_SUFFIX):
        return _SERVER_EXTENSIONS["transcript.json"]
    ext = extension_of(name)
    if ext in _LEGACY:
        raise ValueError(f".{ext} files are not supported; save it as {ext}x")
    media = media_type_of(media_type)
    return (
        _SERVER_EXTENSIONS.get(ext)
        or _EXTENSIONS.get(ext)
        or _MEDIA_EXTENSIONS.get(ext)
        or _SERVER_MEDIA_TYPES.get(media)
        or _MEDIA_TYPES.get(media)
        or _MEDIA_MEDIA_TYPES.get(media, DEFAULT_FORMAT)
    )


def read_format(name: str, media_type: str = "", declared: str = "") -> str:
    """`format_of`, or '' for a name or a declared format it refuses."""
    try:
        return format_of(name, media_type, declared)
    except ValueError:
        return ""
