"""Files of the binary formats the reference extractor parses, built byte by byte
for the tests: a PDF of text pages and image pages, with an outline, a DOCX of
paragraphs and a PPTX of slides."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Sequence

from pypdf import PdfWriter

# A page that draws its image through a form XObject, as many scans do, and one
# that draws it inline in its content stream, as some scanners write a page.
FORM_IMAGE = "\x00form"
INLINE_IMAGE = "\x00inline"
FORM_INLINE_IMAGE = "\x00form-inline"  # a form whose own stream draws the image inline
IMAGE = "\x00image"  # an image XObject drawn from the page, as None draws a page of one
UNDRAWN_IMAGE = "\x00undrawn"  # an image the page's resources hold and its content never draws


def pdf(
    pages: list[str | tuple[str, str] | None],
    outline: list[tuple[str, int, list[tuple[str, int]]]],
    *,
    broken_cmap: bool = False,
) -> bytes:
    """A PDF of `pages` with `outline` entries `(title, page index, children)`. A page
    is its lines; None, FORM_IMAGE, INLINE_IMAGE or FORM_INLINE_IMAGE for a page
    of one image; or `(lines, kind)` for a page of text that also draws an image
    of `kind` (any of the above, or IMAGE). UNDRAWN_IMAGE as `kind` names an
    image in the page's resources that its content never draws. With
    `broken_cmap`, the font's character map gives `A` a lone surrogate."""
    objs: list[bytes] = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    cmap = b""
    if broken_cmap:
        body = (
            b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap"
            b" 1 begincodespacerange <00> <FF> endcodespacerange"
            b" 1 beginbfchar <41> <D800> endbfchar endcmap end end"
        )
        cmap = b" /ToUnicode %d 0 R" % add(
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(body), body)
        )
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica%s >>" % cmap)
    image = add(
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray"
        b" /BitsPerComponent 8 /Length 1 >>\nstream\n\x00\nendstream"
    )
    form = add(
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1]"
        b" /Resources << /XObject << /Im1 %d 0 R >> >>"
        b" /Length 7 >>\nstream\n/Im1 Do\nendstream" % image
    )
    inline = b"BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI"
    form_inline = add(
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << >> /Length %d >>"
        b"\nstream\n%s\nendstream" % (len(inline), inline)
    )
    pages_id = len(objs) + 1 + 2 * len(pages)  # after every page and its contents
    page_ids = []
    # Each kind of image as the content that draws it and the XObjects it names.
    drawn = {
        INLINE_IMAGE: (b"q 100 0 0 100 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q", b""),
        FORM_INLINE_IMAGE: (b"q 100 0 0 100 0 0 cm /Fm1 Do Q", b"/Fm1 %d 0 R" % form_inline),
        IMAGE: (b"q 100 0 0 100 0 0 cm /Im1 Do Q", b"/Im1 %d 0 R" % image),
        FORM_IMAGE: (b"q 100 0 0 100 0 0 cm /Im1 Do Q", b"/Im1 %d 0 R" % form),
        UNDRAWN_IMAGE: (b"", b"/Im1 %d 0 R" % image),
    }
    for page in pages:
        if page is None:
            text, kind = "", IMAGE
        elif isinstance(page, tuple):
            text, kind = page
        elif page in drawn:
            text, kind = "", page
        else:
            text, kind = page, ""
        stream, xobjects = drawn.get(kind, (b"", b""))
        if text:
            lines = b" ".join(b"(%s) Tj 0 -20 Td" % line.encode() for line in text.split("\n"))
            stream = b"BT /F1 12 Tf 72 720 Td " + lines + b" ET " + stream
        fonts = b" /Font << /F1 %d 0 R >>" % font if text else b""
        images = b" /XObject << %s >>" % xobjects if xobjects else b""
        res = b"<<%s%s >>" % (fonts, images)
        contents = add(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
        page_ids.append(
            add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792]"
                b" /Contents %d 0 R /Resources %s >>" % (pages_id, contents, res)
            )
        )
    kids = b" ".join(b"%d 0 R" % p for p in page_ids)
    assert add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(pages))) == pages_id
    writer = PdfWriter()
    writer.append(io.BytesIO(_assemble(objs, pages_id)))
    for title, page, children in outline:
        parent = writer.add_outline_item(title, page)
        for child, child_page in children:
            writer.add_outline_item(child, child_page, parent=parent)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _assemble(objs: list[bytes], pages_id: int) -> bytes:
    catalog = len(objs) + 1
    objs = [*objs, b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id]
    out, offsets = bytearray(b"%PDF-1.7\n"), []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objs) + 1,
        catalog,
        xref,
    )
    return bytes(out)


# A 4 by 2 black image, an image XObject's entries and stream.
GRAY_IMAGE = (
    b"/Width 4 /Height 2 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 8 >>\nstream\n"
    + bytes(8)
)


def laid_out_pdf(
    pages: list[bytes],
    *,
    rotate: tuple[int, ...] = (),
    width: float = 612,
    image: bytes | list[bytes] = b"",
    forms: tuple[bytes, ...] = (),
    chain: tuple[bytes, ...] = (),
    cmap: bytes = b"",
) -> bytes:
    """A PDF of `pages`, each its content stream as written: fonts F1
    (Helvetica), F2 (Helvetica-Bold) and F3 (Courier), and with `cmap` F4, a
    Helvetica whose codes read through that ToUnicode map, `width` points wide and
    792 high, and `/Rotate 90` on the pages `rotate` lists. `image` is an image
    XObject's dictionary entries and stream (`/Width 1 ... >>\nstream\n...`),
    drawn as /Im1, or a list of them, drawn as /Im1, /Im2 and on. `forms` are
    form XObjects' content streams, drawn as /Fm1, /Fm2 and on, with the page's
    fonts. `chain` is form content streams each holding the next in its own
    resources (/Ch1 holds /Ch2, the last holds /Im1), as a real file nests them;
    the page holds /Ch1."""
    objs: list[bytes] = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    fonts = b" ".join(
        b"/F%d %d 0 R"
        % (
            i,
            add(
                b"<< /Type /Font /Subtype /Type1 /BaseFont /%s /Encoding /WinAnsiEncoding >>" % name
            ),
        )
        for i, name in enumerate((b"Helvetica", b"Helvetica-Bold", b"Courier"), start=1)
    )
    if cmap:
        ref = add(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(cmap), cmap))
        fonts += b" /F4 %d 0 R" % add(
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode %d 0 R >>" % ref
        )
    entries = [
        b"/Im%d %d 0 R" % (n, add(b"<< /Type /XObject /Subtype /Image " + one + b"\nendstream"))
        for n, one in enumerate([image] if isinstance(image, bytes) else image, start=1)
        if one
    ] + [
        b"/Fm%d %d 0 R"
        % (
            n,
            add(
                b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << /Font << %s >> >>"
                b" /Length %d >>\nstream\n%s\nendstream" % (fonts, len(one), one)
            ),
        )
        for n, one in enumerate(forms, start=1)
    ]
    if chain:
        inner = b"/Im1 %d 0 R" % add(
            b"<< /Type /XObject /Subtype /Image " + GRAY_IMAGE + b"\nendstream"
        )
        for n in range(len(chain), 0, -1):
            one = chain[n - 1]
            ref = add(
                b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << /XObject << %s >> >>"
                b" /Length %d >>\nstream\n%s\nendstream" % (inner, len(one), one)
            )
            inner = b"/Ch%d %d 0 R" % (n, ref)
        entries.append(inner)
    xobjects = b" /XObject << %s >>" % b" ".join(entries) if entries else b""
    pages_id = len(objs) + 1 + 2 * len(pages)
    page_ids = []
    for k, stream in enumerate(pages):
        contents = add(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
        turn = b" /Rotate 90" if k in rotate else b""
        page_ids.append(
            add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d 792]%s"
                b" /Contents %d 0 R /Resources << /Font << %s >>%s >> >>"
                % (pages_id, int(width), turn, contents, fonts, xobjects)
            )
        )
    kids = b" ".join(b"%d 0 R" % p for p in page_ids)
    assert add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(pages))) == pages_id
    return _assemble(objs, pages_id)


def text_at(x: float, y: float, text: str, font: int = 1, size: float = 11) -> bytes:
    """One run of text at (x, y) from the page's bottom left."""
    return b"BT /F%d %g Tf %g %g Td (%s) Tj ET\n" % (font, size, x, y, text.encode("latin-1"))


def rule(x0: float, y0: float, x1: float, y1: float) -> bytes:
    """A stroked line."""
    return b"%g %g m %g %g l S\n" % (x0, y0, x1, y1)


# The namespace declarations of a DOCX part and of a PPTX part, and the base of a
# relationship's type.
WORD_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
SLIDE_NS = (
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)
MC_NS = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def zip_parts(parts: dict[str, str | bytes]) -> bytes:
    """A zip container of `parts`, each a part's name and its content."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, xml in parts.items():
            z.writestr(name, xml)
    return buf.getvalue()


def rels(*entries: tuple[str, str, str]) -> str:
    """A relationships part of `(id, type, target)` entries."""
    body = "".join(
        f'<Relationship Id="{i}" Type="{REL_TYPE}/{t}" Target="{target}"/>'
        for i, t, target in entries
    )
    return f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{body}</Relationships>'


def wp(text: str, style: str = "", extra: str = "") -> str:
    """One DOCX paragraph of `text`, with a paragraph style and `extra` paragraph
    properties."""
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/>{extra}</w:pPr>' if style or extra else ""
    return f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"


def docx(
    body: str, *, footnotes: str = "", styles: str = "", background: str = "", settings: str = ""
) -> bytes:
    """A DOCX whose document part holds `body`, with heading and title styles and
    `styles` (more style elements, the document defaults), a page colour of
    `background` when one is given, and a settings part of `settings` when given."""
    style_part = (
        f"<w:styles {WORD_NS}>"
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Rubric"><w:name w:val="Rubric"/>'
        '<w:basedOn w:val="Chapter"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Chapter"><w:name w:val="Chapter"/>'
        '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
        f"{styles}</w:styles>"
    )
    page = f'<w:background w:color="{background}"/>' if background else ""
    parts = {
        "word/document.xml": (
            f"<w:document {WORD_NS} {MC_NS}>{page}<w:body>{body}</w:body></w:document>"
        ),
        "word/styles.xml": style_part,
    }
    if footnotes:
        parts["word/footnotes.xml"] = f"<w:footnotes {WORD_NS}>{footnotes}</w:footnotes>"
    if settings:
        parts["word/settings.xml"] = f"<w:settings {WORD_NS}>{settings}</w:settings>"
    return zip_parts(parts)


def slide(shapes: str, show: str = "") -> str:
    """A slide part of `shapes`."""
    return f"<p:sld {SLIDE_NS}{show}><p:cSld><p:spTree>{shapes}</p:spTree></p:cSld></p:sld>"


def sp(text: str, ph: str | None = None) -> str:
    """One slide shape of `text`, a paragraph a line, in the placeholder `ph`."""
    nv = f'<p:nvPr><p:ph type="{ph}"/></p:nvPr>' if ph else "<p:nvPr/>"
    paras = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in text.split("\n"))
    return f"<p:sp><p:nvSpPr>{nv}</p:nvSpPr><p:txBody>{paras}</p:txBody></p:sp>"


def pptx(slides: Sequence[str] | None = None) -> bytes:
    """A deck of `slides`, each a slide part (`slide`), in deck order. With none
    given: a titled slide with a group, a table and notes, a hidden slide, a slide
    of one picture and an empty slide, whose part names are not in deck order."""
    if slides is not None:
        ids = "".join(f'<p:sldId id="{256 + n}" r:id="s{n}"/>' for n in range(len(slides)))
        return zip_parts(
            {
                "ppt/presentation.xml": (
                    f"<p:presentation {SLIDE_NS}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>"
                ),
                "ppt/_rels/presentation.xml.rels": rels(
                    *((f"s{n}", "slide", f"slides/slide{n + 1}.xml") for n in range(len(slides)))
                ),
                **{f"ppt/slides/slide{n + 1}.xml": xml for n, xml in enumerate(slides)},
            }
        )
    table = (
        "<p:graphicFrame><a:graphic><a:graphicData><a:tbl>"
        "<a:tr><a:tc><a:txBody><a:p><a:r><a:t>Region</a:t></a:r></a:p></a:txBody></a:tc>"
        "<a:tc><a:txBody><a:p><a:r><a:t>Growth</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
        "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
    )
    notes = f"<p:notes {SLIDE_NS}><p:cSld><p:spTree>{sp('1', 'sldNum')}{sp('Mention EMEA.', 'body')}</p:spTree></p:cSld></p:notes>"
    parts = {
        "ppt/presentation.xml": (
            f"<p:presentation {SLIDE_NS}><p:sldIdLst>"
            '<p:sldId id="256" r:id="rB"/><p:sldId id="257" r:id="rA"/><p:sldId id="258" r:id="rC"/>'
            '<p:sldId id="259" r:id="rD"/></p:sldIdLst></p:presentation>'
        ),
        "ppt/_rels/presentation.xml.rels": rels(
            ("rA", "slide", "slides/slide1.xml"),
            ("rB", "slide", "slides/slide2.xml"),
            ("rC", "slide", "slides/slide3.xml"),
            ("rD", "slide", "slides/slide4.xml"),
        ),
        # The deck's order is the id list's, not the part names'.
        "ppt/slides/slide2.xml": slide(
            sp("Revenue grew\nCosts flat")
            + sp("Quarterly review", "title")
            + f"<p:grpSp>{sp('Grouped note')}</p:grpSp>"
            + table
        ),
        "ppt/slides/_rels/slide2.xml.rels": rels(
            ("n1", "notesSlide", "../notesSlides/notesSlide1.xml")
        ),
        "ppt/notesSlides/notesSlide1.xml": notes,
        "ppt/slides/slide1.xml": slide(sp("Untitled body"), show=' show="0"'),
        "ppt/slides/slide3.xml": slide("<p:pic/>"),
        "ppt/slides/slide4.xml": slide(""),
    }
    return zip_parts(parts)
