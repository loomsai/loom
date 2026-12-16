"""The public source export reads pinned Git trees within fixed bounds."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from examples.software_factory.evals.flask.historical import FrozenSource, git
from examples.software_factory.harbor.source_tree import index_roots, indexed_files, source_files


class SourceTreeContracts(unittest.TestCase):
    def test_source_export_reads_normalized_roots_as_literal_paths_in_real_git(self):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory())) / "mirror"
        names = ("src/x/a.py", "src/*/b.py", "tests/t.py", "docs/d.md", "other/o.py", "srcx/s.py")
        for name in (*names, ".hidden/h.py"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(name)
        # Binary blobs: the export drops both, and the verifier must agree.
        (repo / "src/x/nul.py").write_bytes(b"a\0b")
        (repo / "src/x/latin.py").write_bytes(b"\xff")
        git(repo, "init", "--quiet")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=P", "-c", "user.email=p@example.com", "commit", "-qm", "Base")
        commit = git(repo, "rev-parse", "HEAD").decode().strip()
        tree = FrozenSource(repo, commit).files()
        for roots, expected in [
            (["src/", "tests/./", "docs//"], names[:4]),
            ([".", "src"], names),
            (["src/*"], ("src/*/b.py",)),
            (["src/x/a.py"], ("src/x/a.py",)),
        ]:
            with self.subTest(roots=roots):
                exported = source_files(repo, commit, roots)
                self.assertEqual(exported, {name: name for name in expected})
                # The task-source verifier selects with indexed_files; both must agree.
                self.assertEqual(indexed_files(tree, index_roots(roots)), exported)
        # Without literal pathspecs, ':/src/x' matches src/x from the top and
        # ls-tree refuses ':(glob)' magic.
        for root in (":/src/x", ":(glob)src/**"):
            with self.subTest(magic_root=root):
                with self.assertRaisesRegex(PermissionError, "Indexed text tree is empty"):
                    source_files(repo, commit, [root])
        for roots in (["src/../private"], [".private"], ["src\0"], []):
            with self.subTest(refused_roots=roots):
                with patch("examples.software_factory.harbor.source_tree.git") as run:
                    with self.assertRaises(PermissionError):
                        source_files(repo, commit, roots)
                    run.assert_not_called()

    def test_source_tree_rejects_symlinks_and_unbounded_blobs(self):
        def symlink_tree(*args, **kwargs):
            if "rev-parse" in args:
                return ("a" * 40 + "\n").encode()
            if "ls-tree" in args:
                return b"120000 blob " + b"b" * 40 + b"\tsrc/project/link.py\0"
            raise AssertionError("No blob should be read for a symlink")

        def oversized(*args, **kwargs):
            if "rev-parse" in args:
                return ("a" * 40 + "\n").encode()
            if "ls-tree" in args:
                return b"100644 blob " + b"b" * 40 + b"\tsrc/project/big.py\0"
            if "-s" in args:
                return b"1048577\n"
            raise AssertionError("No blob should be read past the size bound")

        with patch("examples.software_factory.harbor.source_tree.git", side_effect=symlink_tree):
            with self.assertRaises(PermissionError):
                source_files("repo", "a" * 40, ["src/project"])

        def files_of_one_mib(count):
            def fake_git(*args, **kwargs):
                if "rev-parse" in args:
                    return ("a" * 40 + "\n").encode()
                if "ls-tree" in args:
                    return b"".join(
                        b"100644 blob " + b"b" * 40 + b"\tsrc/project/f%d.py\0" % n
                        for n in range(count)
                    )
                return b"1048576\n" if "-s" in args else b"x"

            return fake_git

        # Twenty files of exactly 1 MiB meet both bounds; a twenty-first exceeds the total.
        with patch(
            "examples.software_factory.harbor.source_tree.git", side_effect=files_of_one_mib(20)
        ):
            self.assertEqual(len(source_files("repo", "a" * 40, ["src/project"])), 20)
        for fake_git in (oversized, files_of_one_mib(21)):
            with patch("examples.software_factory.harbor.source_tree.git", side_effect=fake_git):
                with self.assertRaises(ValueError):
                    source_files("repo", "a" * 40, ["src/project"])


if __name__ == "__main__":
    unittest.main()
