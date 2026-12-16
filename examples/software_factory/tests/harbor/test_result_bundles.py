"""Committed result bundles match the file hashes their manifests pin."""

import hashlib
import json
import unittest
from pathlib import Path

RESULTS = Path(__file__).resolve().parents[2] / "evals/flask/results"


class ResultBundles(unittest.TestCase):
    def test_every_manifest_pins_its_committed_files(self):
        manifests = sorted(RESULTS.glob("*/manifest.json"))
        self.assertTrue(manifests)
        for manifest in manifests:
            for name, sha256 in json.loads(manifest.read_text())["files"].items():
                with self.subTest(bundle=manifest.parent.name, file=name):
                    path = manifest.parent / name
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), sha256)


if __name__ == "__main__":
    unittest.main()
