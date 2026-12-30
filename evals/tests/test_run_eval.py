"""Parts of run_eval.py that need no agent."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import measure as M
import run_eval as R


class Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()


class HiddenPaths(Tmp):
    def hidden(self, case_dir, out_dir):
        return R.hidden_paths({"repo": "/home/x/src/r"}, Path(case_dir), Path(out_dir), Path("/home/x/.cache/checkouts/run-a"), Path("/tmp/ks-a"))

    def test_shared_directories_are_not_hidden_whole(self):
        hidden = self.hidden("/tmp/case", "/tmp/20260101")
        self.assertIn("/tmp/case", hidden)
        self.assertIn("/tmp/20260101", hidden)
        self.assertFalse({"/tmp", str(Path.home())} & set(hidden))
        self.assertNotIn(str(Path.home()), self.hidden(Path.home() / "case", "/x/results/1"))

    def test_other_results_in_a_shared_directory_are_hidden(self):
        for name in ("old", "new"):
            (self.t / name).mkdir()
            (self.t / name / "manifest.json").write_text("{}")
        (self.t / "unrelated").mkdir()
        with mock.patch.object(R, "shared_dirs", lambda: {self.t}):
            hidden = self.hidden("/c/cases/x", self.t / "new")
        self.assertLessEqual({str(self.t / "old"), str(self.t / "new")}, set(hidden))
        self.assertNotIn(str(self.t / "unrelated"), hidden)

    def test_unfinished_experiments_and_checks_in_a_shared_directory_are_hidden(self):
        names = {"20260101-101010", "check-toy-20260101-101010", "check-replay-20260101-101010-123456"}
        for name in names | {"check-in"}:
            (self.t / name).mkdir()
        with mock.patch.object(R, "shared_dirs", lambda: {self.t}):
            hidden = self.hidden("/c/cases/x", self.t / "new")
        self.assertLessEqual({str(self.t / n) for n in names}, set(hidden))
        self.assertNotIn(str(self.t / "check-in"), hidden)

    def test_every_case_knows_every_replayed_run(self):
        a, b = {"from": "/y/1/run-001"}, {"from": "/y/2/run-001"}
        m = {"cases": {"plain": {"dir": "x"}, "x@1": {"dir": "x", "start": a}, "x@2": {"dir": "x", "start": b}}}
        with mock.patch.object(R, "load_case", lambda name, cases_dir: (Path(name), {}, "base")):
            cases = R.load_cases(m, mock.Mock())
        self.assertEqual([c["replays"] for _, c, _ in cases.values()], [[a, b]] * 3)

    def test_everything_next_to_a_replayed_run_is_hidden(self):
        kept = self.t / "other-work/run-kept"
        kept.mkdir(parents=True)
        case = {"repo": "/home/x/src/r", "replays": [{"from": "/y/results/20260101-101010/run-001", "work_dir": str(kept.parent)}]}
        hidden = R.hidden_paths(case, Path("/c/cases/x"), Path("/x/results/1"), Path("/home/x/.cache/checkouts/run-a"), Path("/tmp/ks-a"))
        self.assertLessEqual({"/y/results", str(kept)}, set(hidden))

    def test_ordinary_parents_are_hidden(self):
        self.assertLessEqual({"/c/cases", "/x/results", "/home/x/src/r"}, set(self.hidden("/c/cases/x", "/x/results/1")))

    def test_the_default_scratchpads_are_hidden(self):
        with mock.patch.object(R, "claude_tmp", lambda: self.t / "claude-1"):
            self.assertNotIn(str(self.t / "claude-1"), self.hidden("/c/cases/x", "/x/results/1"))
            (self.t / "claude-1").mkdir()
            self.assertIn(str(self.t / "claude-1"), self.hidden("/c/cases/x", "/x/results/1"))


class Transcript(Tmp):
    def test_unicode_line_separators_do_not_split_an_event(self):
        f = self.t / "transcript.jsonl"
        for sep in "\u2028\u2029\x85":
            f.write_text(json.dumps({"type": "result", "result": f"a{sep}b", "total_cost_usd": 3}, ensure_ascii=False) + "\n")
            a = R.summarize_transcript(f, 1, False)
            self.assertEqual((a["has_result"], a["cost_usd"], a["stray_output"]), (True, 3, ""))
            self.assertEqual(len(list(M._events(f))), 1)

    def test_a_failing_measurement_is_recorded_not_raised(self):
        f = self.t / "transcript.jsonl"
        f.write_text(json.dumps({"type": "result", "total_cost_usd": 3}) + "\n")
        with mock.patch.object(M, "measure", side_effect=KeyError("boom")):
            a = R.summarize_transcript(f, 1, False)
        self.assertEqual(a["cost_usd"], 3)
        self.assertIn("boom", a["behaviour"]["error"])


class Grading(Tmp):
    def setUp(self):
        super().setUp()
        self.work = self.t / "w"
        self.work.mkdir()
        self.git("init", "-q")
        self.base = self.commit({"a.txt": "1", "test_own.txt": "own"})

    def git(self, *a):
        return R.sh(["git", "-C", str(self.work), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a]).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            (self.work / name).write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "x")
        return self.git("rev-parse", "HEAD")

    def grade(self, sha, *graders):
        run = self.t / "run"
        run.mkdir()
        return R.grade_commit({"graders": list(graders)}, self.t, self.work, run, self.base, sha)

    def test_path_graders_understand_non_ascii_names(self):
        g = self.grade(self.commit({"Tests/Ändring å.cs": "x\ny\n"}), {"name": "within", "changed_paths_within": ["Tests/*"]},
                       {"name": "match", "changed_path_matches": "Tests/Ä*"})
        self.assertEqual((g["graders"], g["files_changed"], g["lines_added"]), ({"within": True, "match": True}, 1, 2))

    def test_files_copied_for_one_grader_are_gone_for_the_next(self):
        (self.t / "hidden.txt").write_text("hidden")
        copy = {"hidden.txt": "test_new.txt"}
        g = self.grade(self.base,
                       {"name": "criteria", "dimension": "acceptance", "copy": copy | {"./hidden.txt": "test_own.txt"}, "run": "grep -q hidden test_own.txt && test -e test_new.txt && false"},
                       {"name": "suite", "dimension": "regression", "run": "test ! -e test_new.txt && grep -qx own test_own.txt"},
                       {"name": "cleans-up-itself", "copy": copy, "run": "rm test_new.txt"})
        self.assertEqual(g["graders"], {"criteria": False, "suite": True, "cleans-up-itself": True})


if __name__ == "__main__":
    unittest.main()
