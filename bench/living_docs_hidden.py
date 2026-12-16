"""The hidden-text corpus: how often a passage the extractor marks hidden is one a reader of
the rendered original can see (the target: at most 0.5 % of flagged passages on a
1,000-document corpus with 100 searchable scans, and none on the scans).

The corpus is 1,000 public documents, 400 DOCX, 300 HTML and 300 PDF of which at least 100
are scanned or OCR'd PDFs and at least 30 of those stamped, from the public corpora
bench/living_docs/README.md names. A manifest lists them: JSONL rows
`{path, kind, scan, stamped, corpus}`, `kind` one of docx, html, pdf, `scan` true for a
scanned page with a text layer, `stamped` true for a scan with visible text over its page
image (a Bates number, a filing header, a page number: the extractor keeps such a scan's
text layer, `pdffile._STAMP_SHARE`), `path` relative to the manifest. Neither the manifest
nor the documents are committed.

    extract  each document through the reference extractor (`extractor/`, in this process):
             documents.jsonl (kind, scan, whether it was checked, its flags, an error) and
             flags.jsonl (a row per marked passage: reason, place and text).
    sample   up to --n documents with flags drawn with --seed (all of them when fewer);
             every flagged passage of each goes to hidden_labels.jsonl. A person opens the
             original and sets `label` to `visible` when a reader of the rendered document
             sees the passage, else `hidden`.
    score    the false-positive share, visible / labelled passages, with its Wilson 90 %
             interval; the flags on scans, each one a failure; the corpus against its
             make-up, which the target needs. Writes hidden_score.json.

Run (no provider is called):

    export PYTHONPATH=$PWD
    .venv/bin/python bench/living_docs_hidden.py extract --manifest corpus/manifest.jsonl \\
        --out hidden
    .venv/bin/python bench/living_docs_hidden.py sample --out hidden --seed 7
    .venv/bin/python bench/living_docs_hidden.py score --out hidden
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "extractor"))

from bench.living_docs_label import Rate, read_jsonl, write_jsonl, write_new  # noqa: E402

FALSE_POSITIVE_MAX = 0.005  # the target
MAKE_UP = {"docx": 400, "html": 300, "pdf": 300}
SCANS_MIN = 100
STAMPED_MIN = 30  # of the scans
SAMPLE = 100
TEXT_CHARS = 500  # of a passage, in the label file
LABELS = ("visible", "hidden")


def flags_of(path: Path, row: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A document's documents.jsonl row and its flags.jsonl rows."""
    from loom_extractor.source import ExtractionError, extract

    doc = {k: row[k] for k in ("path", "kind", "scan", "stamped", "corpus")}
    try:
        artifact = extract(path.read_bytes(), path.name)
    except (ExtractionError, OSError) as e:
        return doc | {"checked": False, "flags": 0, "error": str(e)}, []
    except Exception as e:  # noqa: BLE001 — one malformed public document must not end the run
        failed = f"the parser failed on this file: {type(e).__name__}"  # as the child refuses it
        return doc | {"checked": False, "flags": 0, "error": failed}, []
    flags = [
        {
            "flag_id": f"{row['path']}#{b.id}",
            "path": row["path"],
            "kind": row["kind"],
            "scan": row["scan"],
            "reason": b.attrs["hidden_text"]["reason"],
            "place": b.attrs["hidden_text"]["place"],
            "text": b.text[:TEXT_CHARS],
        }
        for b in artifact.blocks
        if "hidden_text" in b.attrs
    ]
    checked = bool(artifact.attrs.get("hidden_checked"))
    return doc | {"checked": checked, "flags": len(flags), "error": ""}, flags


def extract_corpus(manifest: Path, out: Path) -> None:
    docs, flags = [], []
    for row in read_jsonl(manifest):
        doc, found = flags_of(manifest.parent / row["path"], row)
        docs.append(doc)
        flags += found
    write_jsonl(out / "documents.jsonl", docs)
    write_jsonl(out / "flags.jsonl", flags)
    print(f"{len(docs)} documents, {len(flags)} flagged passages")


def draw(flags: Sequence[Mapping[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    """Every flagged passage of up to `n` flagged documents drawn with `seed`, unlabelled."""
    paths = sorted({f["path"] for f in flags})
    picked = set(random.Random(seed).sample(paths, min(n, len(paths))))
    return [{**f, "label": ""} for f in flags if f["path"] in picked]


def make_up(docs: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The corpus's documents by kind, its scans and its stamped scans, against MAKE_UP,
    SCANS_MIN and STAMPED_MIN: a document whose extraction failed was never read, so it
    counts toward none of them."""
    listed = list(docs)
    read = [d for d in listed if not d["error"]]
    kinds = Counter(d["kind"] for d in read)
    scans = sum(1 for d in read if d["scan"])
    stamped = sum(1 for d in read if d["scan"] and d["stamped"])
    return {
        "kinds": dict(sorted(kinds.items())),
        "scans": scans,
        "stamped": stamped,
        "as_planned": all(kinds[k] == n for k, n in MAKE_UP.items())
        and scans >= SCANS_MIN
        and stamped >= STAMPED_MIN,
        "unchecked": sum(1 for d in listed if not d["checked"]),
        "errors": len(listed) - len(read),
    }


def score(out: Path) -> dict[str, Any]:
    labels = read_jsonl(out / "hidden_labels.jsonl")
    if bad := [i for i, r in enumerate(labels, 1) if r["label"] not in ("", *LABELS)]:
        raise SystemExit(f"hidden_labels.jsonl rows {bad}: a label is one of {LABELS}")
    labelled = [r for r in labels if r["label"]]
    share = Rate(sum(1 for r in labelled if r["label"] == "visible"), len(labelled))
    scan_flags = sum(1 for f in read_jsonl(out / "flags.jsonl") if f["scan"])
    reasons = Counter(r["reason"] for r in labelled if r["label"] == "visible")
    corpus = make_up(read_jsonl(out / "documents.jsonl"))
    # the target holds on the planned corpus only, every drawn passage labelled
    measured = corpus["as_planned"] and share.point is not None and len(labelled) == len(labels)
    return {
        "false_positives": share.as_dict(),
        "visible_by_reason": dict(sorted(reasons.items())),
        "unlabelled": len(labels) - len(labelled),
        "scan_flags": scan_flags,
        "corpus": corpus,
        "passes": measured and share.k <= FALSE_POSITIVE_MAX * share.n and scan_flags == 0,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("extract")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("sample")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--n", type=int, default=SAMPLE)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--force", action="store_true", help="overwrite an existing label file")
    p = sub.add_parser("score")
    p.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.command == "extract":
        args.out.mkdir(parents=True, exist_ok=True)
        extract_corpus(args.manifest, args.out)
    elif args.command == "sample":
        rows = draw(read_jsonl(args.out / "flags.jsonl"), args.n, args.seed)
        write_new(args.out / "hidden_labels.jsonl", rows, args.force)
    else:
        report = score(args.out)
        (args.out / "hidden_score.json").write_text(json.dumps(report, indent=2, sort_keys=True))
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
