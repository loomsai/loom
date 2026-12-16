"""`to_markdown`: what of an HTML page is its text."""

from __future__ import annotations

from loom_source_worker.readers.html_text import to_markdown

_PAGE = """<!DOCTYPE html>
<html>
<head>
  <title>  Install the
    agent </title>
  <style>main { color: red; }</style>
  <script>window.tracker = "head script";</script>
</head>
<body>
  <header><h1>Site banner</h1></header>
  <nav><ul><li><a href="/">Home menu entry</a></li></ul></nav>
  <main>
    <h1>Install the agent</h1>
    <p>Download the <a href="/files/agent.tar.gz">release archive</a> &amp; unpack it.</p>
    <script>document.write("inline script")</script>
    <aside>Related reading box</aside>
    <h2>Steps</h2>
    <ul>
      <li>Open a shell</li>
      <li>Run the installer
        <ol><li>as root</li><li>with <code>--yes</code></li></ol>
      </li>
    </ul>
    <pre><code>agent install \\
  --yes

agent status</code></pre>
    <table>
      <tr><th>Flag</th><th>Meaning</th></tr>
      <tr><td>--yes</td><td>No prompt</td></tr>
    </table>
    <form action="/search"><label>Search the docs</label><input name="q"></form>
  </main>
  <footer>Copyright footer line</footer>
</body>
</html>"""


def test_navigation_scripts_and_forms_leave_no_text() -> None:
    """Fails when the text of a script, a style, a navigation block, a page header or
    footer, an aside or a form reaches the page's text, or a link's address does."""
    title, text = to_markdown(_PAGE)

    assert title == "Install the agent"
    for dropped in (
        "head script",
        "inline script",
        "color: red",
        "Home menu entry",
        "Site banner",
        "Related reading box",
        "Search the docs",
        "Copyright footer line",
        "/files/agent.tar.gz",
    ):
        assert dropped not in text
    # An element the page never closes drops what follows it, and nothing before it.
    assert to_markdown("<body><p>Kept line</p><nav>menu <p>lost line</p></body>").text == (
        "Kept line"
    )


def test_headings_lists_code_and_tables_survive() -> None:
    """Fails when a heading loses its level, a list its items or their order, a code
    block its line breaks and indentation, a table its rows, or a link its text."""
    assert to_markdown(_PAGE).text == "\n".join(
        [
            "# Install the agent",
            "",
            "Download the release archive & unpack it.",
            "",
            "## Steps",
            "",
            "- Open a shell",
            "- Run the installer",
            "  1. as root",
            "  2. with --yes",
            "",
            "```",
            "agent install \\",
            "  --yes",
            "",
            "agent status",
            "```",
            "",
            "Flag | Meaning",
            "--yes | No prompt",
        ]
    )
    # A fence is longer than any run of backticks in the code it holds.
    fenced = to_markdown("<pre>```\nnested\n```</pre>").text
    assert fenced == "````\n```\nnested\n```\n````"


def test_a_table_row_is_one_line_over_paragraphs_line_breaks_and_lists() -> None:
    """Fails when a paragraph, a `<div>`, a line break or a list inside a table cell
    ends the row's line, when a table without them reads otherwise, or when a block
    after a row or after the table no longer starts its own."""
    wrapped = (
        "<table>"
        "<tr><th><p>Flag</p></th><th><div>Meaning</div></th></tr>"
        "<tr><td><p>--yes</p></td><td><p>No prompt.</p><p>Runs as root.</p></td></tr>"
        "<tr><td><div><code>--dir</code></div></td>"
        "<td>Where to<br>unpack<ul><li>a path</li><li>or <code>-</code></li></ul></td></tr>"
        "</table>"
    )
    assert to_markdown(wrapped).text.split("\n") == [
        "Flag | Meaning",
        "--yes | No prompt. Runs as root.",
        "--dir | Where to unpack a path or -",
    ]

    plain = (
        "<table><tr><th>Flag</th><th>Meaning</th></tr>"
        "<tr><td>--yes</td><td>No prompt</td></tr></table>"
    )
    assert to_markdown(plain).text == "Flag | Meaning\n--yes | No prompt"

    # A row ends at `</tr>`, at the next `<tr>` and at `</table>`: what follows it is
    # a block, a list or a row of its own, also on a page that leaves `</tr>` out.
    after = (
        "<table><tr><td><p>a</p></td><td><p>b</p></td></tr><div>Between rows.</div>"
        "<tr><td><p>c</p><td><ol><li>d</li></ol><tr><td>e<td>f</table>"
        "<p>After.</p><ol><li>one</li><li>two</li></ol><p>Last.</p>"
    )
    assert to_markdown(after).text.split("\n") == [
        "a | b",
        "",
        "Between rows.",
        "",
        "c | d",
        "e | f",
        "",
        "After.",
        "",
        "1. one",
        "2. two",
        "",
        "Last.",
    ]


def test_a_list_in_a_table_row_keeps_its_count_past_a_table_in_an_item() -> None:
    """Fails when a list that opens inside a table row is not counted there: a table
    inside one of its items ends the row, and then the items after it lose their
    number, or the list's end closes a list around the outer table."""
    in_a_cell = (
        "<table><tr><td><ol><li>one<table><tr><td>q</td></tr></table></li>"
        "<li>two</li></ol></td></tr></table>"
    )
    assert to_markdown(in_a_cell).text.split("\n") == ["one", "", "q", "", "2. two"]

    around_the_table = (
        "<ol><li>A<table><tr><td><ul><li>x<table><tr><td>q</td></tr></table></li></ul>"
        "</td></tr></table></li><li>B</li></ol>"
    )
    assert to_markdown(around_the_table).text.split("\n") == [
        "1. A",
        "",
        "x",
        "",
        "q",
        "",
        "2. B",
    ]


def test_lists_inside_lists_keep_the_text_near_the_pages_size() -> None:
    """Fails when the indent of a list item deepens with every list around it, so the
    text of a page of lists inside lists grows with the square of the page's size."""
    nested = "<ul><li>x" * 20_000

    lines = to_markdown(nested).text.split("\n")

    assert len(lines) == 20_000
    assert sum(map(len, lines)) <= 3 * len(nested)
    # The indent stops at its bound: an item below it reads as one at the bound.
    assert lines[:3] == ["- x", "  - x", "    - x"]
    assert lines[8] == lines[9] == lines[-1] == "  " * 8 + "- x"


def test_a_page_without_main_falls_back_to_body() -> None:
    """Fails when a page with no `<main>` loses its text, when `<article>` is not
    preferred to the body around it, or when text outside `<main>` is kept beside it."""
    plain = "<html><head><title>Notes</title></head><body><h1>Notes</h1><p>Body text.</p>"
    assert to_markdown(plain) == ("Notes", "# Notes\n\nBody text.")

    article = (
        "<body><div>Cookie banner</div>"
        "<article><h2>First post</h2><p>One.</p></article>"
        "<article><h2>Second post</h2><p>Two.</p></article>"
        "<div>Share buttons</div></body>"
    )
    assert to_markdown(article).text == "## First post\n\nOne.\n\n## Second post\n\nTwo."

    both = "<body><p>Outside.</p><main><p>Inside.</p><article><p>Nested.</p></article></main>"
    assert to_markdown(both).text == "Inside.\n\nNested."
    # A page that names no title has none, and a fragment with no body is all text.
    assert to_markdown("<p>Only a fragment.</p>") == ("", "Only a fragment.")
