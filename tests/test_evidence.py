"""Check proposal retention and provider reporting with synthetic evidence."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import retention
import tokens


class Retention(unittest.TestCase):
    def test_partial_and_reverted_edits(self):
        base = ["top", "old", "middle", "old", "bottom"]
        proposal = ["top", "new", "middle", "new", "bottom"]
        final = ["top", "new", "middle", "old", "bottom"]
        result = retention.compare(base, proposal, final)
        self.assertEqual(result["retained_additions"], 1)
        self.assertEqual(result["retained_deletions"], 1)
        self.assertEqual(result["local_deletions"], 1)
        self.assertEqual(result["local_additions"], 1)
        reverted = retention.compare(base, proposal, base)
        self.assertEqual(reverted["retained_additions"], 0)
        self.assertEqual(reverted["retained_deletions"], 0)

    def test_new_duplicate_and_deleted_lines(self):
        for base, proposal, final, added, deleted in (
            ([], ["a", "a"], ["a"], 1, 0),
            (["a"], ["a", "a"], ["a"], 0, 0),
            (["a"], [], [], 0, 1),
            (["a"], ["b"], ["c"], 0, 1),
            ([], ["a", "b"], ["a", "b"], 2, 0),
        ):
            result = retention.compare(base, proposal, final)
            self.assertEqual(result["retained_additions"], added)
            self.assertEqual(result["retained_deletions"], deleted)
        self.assertIsNone(retention.summary([])["initial"]["file_rate"])


class Provider(unittest.TestCase):
    def test_reasoning_evidence(self):
        final = dict(input_tokens=120, cache_read_input_tokens=20, output_tokens=50)
        row = dict(
            requests=1,
            inputTokens=120,
            outputTokens=50,
            inputTokensDetails=[dict(cached_tokens=20)],
        )
        for value in (34, 0, 51, -1, None):
            row["outputTokensDetails"] = [dict(reasoning_tokens=value)]
            event = dict(providerData=dict(usage=row))
            result = tokens.measure([event], final)
            self.assertEqual(result["usage_quality"], "matched")
            self.assertEqual(result["reasoning_tokens"], value if value in (34, 0) else None)
        other = dict(final, output_tokens=60)
        self.assertEqual(tokens.measure([event], other)["usage_quality"], "mismatch")
        self.assertEqual(tokens.measure([], final)["usage_quality"], "final_only")
        self.assertEqual(tokens.measure([], None)["usage_quality"], "missing")


if __name__ == "__main__":
    unittest.main()
