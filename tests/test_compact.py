"""Exercise the compact review on real Git diffs, without network access."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import delegate
import patches
import sandbox
from common import MODELS


class ReviewView(unittest.TestCase):
    def test_preserve_hunks_modes_and_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "base"
            work = root / "work"
            base.mkdir()
            work.mkdir()
            (base / "first.txt").write_bytes(b"prior\r\n")
            (work / "first.txt").write_bytes(
                b"diff --git base/a work/a\nindex 111..222 100644\n--- path\n+++ path\r\nend"
            )
            (work / "new file.py").write_bytes(b"print('yes')\n")
            (work / "new file.py").chmod(0o700)
            (work / "empty").touch()
            (base / "日志.md").write_bytes(b"deleted\n")
            data = patches.patch(root, "base")
            compact = patches.review_patch(data)
            self.assertLess(len(compact), len(data))
            for row in (
                b"+diff --git base/a work/a",
                b"+index 111..222 100644",
                b"+--- path",
                b"++++ path\r\n",
                b"-prior\r\n",
                b"\\ No newline at end of file",
                b"new file mode 100755",
                b"deleted file mode 100644",
                b"work/new file.py",
                b"work/empty",
            ):
                self.assertIn(row, compact)
            self.assertEqual(
                [
                    line
                    for line in data.split(b"\n")
                    if not line.startswith((b"diff --git ", b"index "))
                ],
                [
                    line
                    for line in compact.split(b"\n")
                    if not line.startswith((b"diff --git ", b"index "))
                ],
            )

    def test_report_risks_without_repeating_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item = dict(id="a" * 32, models=[MODELS[0]])
            response = sandbox.summary(
                dict(summary="recap", risks=["boundary"], blockers="contract missing"), root
            )
            message = delegate.compact_output(item, response, b"example\n")
            head, view = message.split(b"\n", 1)
            self.assertNotIn(b"recap", head)
            self.assertEqual(view, b"example\n-- end review\n")
            obj = json.loads(head)
            self.assertIn("boundary", obj["risks"])
            self.assertEqual(obj["blockers"], "contract missing")
            note = sandbox.summary("review needed", root)
            self.assertIn(b"review needed", delegate.compact_output(item, note, b"change\n"))
            long_note = sandbox.summary(dict(risks=["risk" * 500]), root)
            head = json.loads(delegate.compact_output(item, long_note, b"x\n").split(b"\n", 1)[0])
            self.assertEqual(
                json.loads(Path(head["full_result"]).read_text())["risks"], ["risk" * 500]
            )


if __name__ == "__main__":
    unittest.main()
