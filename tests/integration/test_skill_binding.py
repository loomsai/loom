"""A skill names its namespace with one token, and a read says what the token means for
the caller.

Over HTTP with minted tokens: check, save, decide, get. This test fails when the name
written out is not reported or refuses a save, when the served text differs from the
files that were saved, when a reader below WRITER is answered `writable=true` or no
sentence about the token, or when a built-in answers a binding.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import pytest

from tests.integration._skills import Space, folder, manifest_sha

TOKEN = "{{loom.skill_namespace}}"


@pytest.fixture
def space(control_plane_url: str) -> Space:
    return Space(control_plane_url, "skill-binding")


def test_a_read_says_which_namespace_the_token_names_and_whether_the_caller_writes_there(
    space: Space,
) -> None:
    author = space.person("author@example.test", "writer")
    reviewer = space.person("reviewer@example.test")
    viewer = space.token("sa:skill-reader", "viewer")
    name = space.name()

    # The namespace's name written out is reported, with its file and line, and refuses
    # nothing.
    literal = folder(name, body=f"Save the tag to {space.ns}.")
    checked = space.ok("skill.check", author, files=literal)
    assert (checked["ok"], checked["refusals"]) == (True, [])
    [finding] = [f for f in checked["findings"] if f["code"] == "literal_namespace"]
    assert (finding["path"], finding["line"]) == ("SKILL.md", 6)
    assert TOKEN in finding["message"] and space.ns not in finding["message"]
    draft = space.save(author, literal)
    assert [f["code"] for f in draft["findings"]] == ["literal_namespace"]

    files = folder(name, body=f"Save the tag to {TOKEN}.")
    assert space.ok("skill.check", author, files=files)["findings"] == []
    saved = space.save(author, files, expected_revision=draft["revision"])
    assert saved["content_sha256"] == manifest_sha(files)
    assert space.publish(reviewer, name, saved).status_code == 200

    names = f"`{TOKEN}` in its text names `{space.ns}`"
    got = space.ok("skill.get", viewer, name=name)
    assert got["binding"] == {"namespace": space.ns, "writable": False}
    assert names in got["notice"] and "may not write to it" in got["notice"]
    # The reviewed bytes, under the hash that was approved: the token is not replaced.
    assert got["content"] == files[0]["text"]
    assert got["content_sha256"] == manifest_sha(files)

    written = space.ok("skill.get", author, name=name)
    assert written["binding"] == {"namespace": space.ns, "writable": True}
    assert names in written["notice"] and "may not write to it" not in written["notice"]
    assert written["content"] == got["content"]

    # The older revision holds no token: no sentence about one.
    older = space.ok("skill.get", author, name=name, revision=draft["revision"])
    assert TOKEN not in older["notice"] and older["binding"] == written["binding"]

    builtin = space.ok("skill.get", viewer, name="loom", kind="builtin")
    assert builtin["found"] is True
    assert builtin["binding"] == {"namespace": "", "writable": False}
