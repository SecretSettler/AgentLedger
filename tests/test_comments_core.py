"""Run the browser-side comment tests (change times, autosave) when Node is installed."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node is optional; the browser-side tests require it")
class CommentCoreTests(unittest.TestCase):
    def test_comments_core(self):
        version = subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"], text=True).strip()
        if int(version) < 18:
            self.skipTest("Node 18+ is required for node:test and Response")
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(["node", "--test", str(root / "tests/comments_core.mjs")], cwd=root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
