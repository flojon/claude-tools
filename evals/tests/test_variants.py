import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import variants as V

SKILL = "skills/implement-ticket/SKILL.md"
DOC = "# T\nintro\n## A\none\n```bash\n## not a heading\n```\n### A1\nx\n## B\ntwo\n"


class Sections(unittest.TestCase):
    def test_replaces_through_subsections_and_ignores_fenced_hashes(self):
        self.assertEqual(V.replace_section(DOC, "## A", "## A\nnew"), "# T\nintro\n## A\nnew\n\n## B\ntwo\n")

    def test_missing_duplicate_or_renamed_heading_is_an_error(self):
        for text, heading, new in ((DOC, "## C", "## C\n"), (DOC + "## B\n", "## B", "## B\n"), (DOC, "## B", "## Z\n")):
            with self.assertRaises(V.VariantError):
                V.replace_section(text, heading, new)

    def test_two_factors_cannot_claim_one_section(self):
        defs = V.load_defs()
        defs["variants"]["clash"] = {"ref": "x", "levels": {"delegation": "adaptive", "review": "self"}}
        with self.assertRaisesRegex(V.VariantError, "both replace"):
            V.replacements(defs, "clash")


class Definitions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.defs = V.load_defs()
        cls.dirs = {n: V.materialize_named(n, Path(cls.tmp.name) / n, cls.defs) for n in cls.defs["variants"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def sections(self, name):
        """Each heading's own text, without its subsections."""
        lines = (self.dirs[name] / SKILL).read_text().splitlines()
        hs = V.headings("\n".join(lines))
        out = {"preamble": "\n".join(lines[:hs[0][0]])}
        for (i, _, h), nxt in zip(hs, [*hs[1:], (len(lines),)]):
            out[h] = "\n".join(lines[i:nxt[0]]).rstrip()
        return out

    def changed(self, name):
        a, b = self.sections("outcome-oriented"), self.sections(name)
        self.assertEqual(list(a), list(b), "variants must keep the same headings")
        return {h for h in a if a[h] != b[h]}

    def test_only_declared_sections_differ(self):
        delegation = {"## Orchestration model", "### 5a — Implementation"}
        self.assertEqual(self.changed("adaptive-delegation"), delegation)
        self.assertEqual(self.changed("adaptive-reviews"), {"### 5b — Review"})
        self.assertEqual(self.changed("fully-adaptive"), delegation | {"### 5b — Review"})
        self.assertEqual(self.changed("self-review"), {"## Orchestration model", "### 5b — Review"})

    def test_other_files_are_identical(self):
        for name in set(self.dirs) - {"baseline", "outcome-oriented"}:
            diff = V.diff_dirs(self.dirs["outcome-oriented"], self.dirs[name], "a", "b")
            self.assertEqual({ln for ln in diff.splitlines() if ln.startswith("+++ ")}, {f"+++ b/{SKILL}"})

    def test_fully_adaptive_is_the_sum_of_both_factors(self):
        both, d, r = (self.sections(n) for n in ("fully-adaptive", "adaptive-delegation", "adaptive-reviews"))
        self.assertEqual(both, {**d, "### 5b — Review": r["### 5b — Review"]})

    def test_experiments_use_defined_variants(self):
        for f in (Path(V.__file__).parent / "experiments").glob("*.json"):
            spec = json.loads(f.read_text())
            self.assertLessEqual(set(spec["variants"]), set(self.defs["variants"]))
            for c in spec["comparisons"]:
                self.assertLessEqual({*c["treatment"], *c["control"]}, set(spec["variants"]))


if __name__ == "__main__":
    unittest.main()
