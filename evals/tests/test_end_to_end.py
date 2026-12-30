"""The whole harness on a toy ticket, with fake_claude.py in place of the agent."""
import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE.parent / "run_eval.py"
sys.path.insert(0, str(HERE.parent))
import report


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.t = Path(self._tmp.name).resolve()
        repo = self.t / "repo"
        repo.mkdir()
        self.git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
                                             check=True, capture_output=True, text=True).stdout.strip()
        self.git("init", "-q", "-b", "main")
        (repo / "answer.py").write_text("def answer():\n    return 0\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        (repo / "answer.py").write_text("def answer():\n    return 42\n")
        self.git("commit", "-qam", "fix")
        self.case = self.t / "cases/toy"
        (self.case / "graders").mkdir(parents=True)
        (self.case / "graders/hidden.py").write_text(
            "import json, os, answer\nok = answer.answer() == 42\n"
            "json.dump({'items': {'returns 42': ok, 'is callable': True}}, open(os.environ['KS_GRADE_OUT'], 'w'))\nassert ok\n")
        (self.case / "prompt.md").write_text("do it")
        self.write_case()
        self.fake = self.t / "claude"
        self.fake.write_text(f'#!/bin/sh\nexec {sys.executable} {HERE / "fake_claude.py"} "$@"\n')
        self.fake.chmod(0o755)

    def write_case(self, **extra):
        (self.case / "case.json").write_text(json.dumps({
            "repo": str(self.t / "repo"), "base_commit": self.base, "solution_commit": "main",
            "graders": [{"name": "criteria", "dimension": "acceptance", "copy": {"graders/hidden.py": "hidden.py"},
                         "run": f"PYTHONDONTWRITEBYTECODE=1 {sys.executable} hidden.py"}], **extra}))

    def start(self, *args, plan=None):
        (self.t / "plan.json").write_text(json.dumps({"default": "no-review", **(plan or {})}))
        env = os.environ | {"FAKE_PLAN": str(self.t / "plan.json"), "CLAUDE_CONFIG_DIR": str(self.t / "cfg"), "GH_TOKEN": "x"}
        return subprocess.Popen([sys.executable, str(RUN), *([] if "--review-from" in args else ["--case", "toy"]), "--cases-dir", str(self.t / "cases"), "--out", str(self.t / "out"), "--work-dir", str(self.t / "work"),
                                 "--claude", str(self.fake), *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run_eval(self, *args, plan=None):
        p = self.start(*args, plan=plan)
        r = subprocess.CompletedProcess(p.args, None, *p.communicate())
        r.returncode = p.returncode
        dirs = sorted((self.t / "out").glob("2*"))
        self.out = dirs[-1] if dirs else None
        self.results = [json.loads(p.read_text()) for p in sorted(self.out.glob("run-*/result.json"))] if dirs else []
        return r

    def outcomes(self):
        return [r["outcome"]["class"] for r in self.results]

    def test_experiment_from_start_to_report(self):
        # "Decide for yourself" is only in the adaptive-delegation text.
        r = self.run_eval("--variant", "outcome-oriented", "--variant", "adaptive-delegation", "--runs", "3",
                          plan={"Decide for yourself": "review-fixes"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.outcomes(), ["success"] * 6)
        fixed = next(x for x in self.results if x["variant"] == "adaptive-delegation")
        self.assertFalse(fixed["pre_review_grade"]["passed_required"])  # found although the amend orphaned it
        self.assertEqual(fixed["pre_review_grade"]["dimensions"], {"acceptance": 0.5})
        b = fixed["agent"]["behaviour"]
        self.assertEqual((b["reviewers"], b["edits_after_first_review"], b["session_token_coverage"]), (1, 1, 1.333))
        self.assertAlmostEqual(sum(b["cost_by_role"].values()), 2.0, places=3)
        text = (self.out / "report.md").read_text()
        self.assertIn("| adaptive-delegation | 3 | 3 | 0 | 0 | 0 |", text)
        self.assertIn("can't show a quality gain", text)
        self.assertTrue((self.out / "summary.md").exists() and (self.out / "runs.csv").exists())

    def test_agent_is_blind_and_cannot_read_what_it_must_not(self):
        self.run_eval("--variant", "outcome-oriented", "--variant", "baseline")
        first, second = map(json.loads, (self.t / "plan.json.settings").read_text().splitlines())
        for run in (first, second):
            self.assertNotRegex(run["cwd"] + run["plugin"], "outcome-oriented|baseline")
            self.assertEqual(run["tokens"], [])
            self.assertEqual(run["autoupdate_off"], "1")
            self.assertIn(run["tmp"], run["settings"]["sandbox"]["filesystem"]["allowWrite"])
            self.assertFalse(Path(run["tmp"]).exists())  # its scratchpad would give the next run the solution
            deny = run["settings"]["sandbox"]["filesystem"]["denyRead"]
            self.assertFalse(any(Path(run["tmp"]).is_relative_to(d) for d in deny))
            for hidden in (self.case, self.t / "repo", self.out / "manifest.json"):
                self.assertTrue(any(hidden.is_relative_to(d) for d in deny), hidden)
            self.assertIn(f"Read(/{self.case.parent}/**)", run["settings"]["permissions"]["deny"])
            self.assertFalse(any(Path(run["cwd"]).is_relative_to(d) or Path(run["plugin"]).is_relative_to(d) for d in deny))
            self.assertEqual(run["seen"], [])  # no transcript of an earlier run left behind
            self.assertFalse(Path(run["cwd"]).exists())
        self.assertEqual(*(r["settings"]["permissions"]["deny"] for r in (first, second)))
        self.assertNotEqual(first["tmp"], second["tmp"])

    def test_checkouts_left_by_other_runs_are_hidden(self):
        self.run_eval("--variant", "outcome-oriented", "--runs", "2", "--keep")
        first, second = map(json.loads, (self.t / "plan.json.settings").read_text().splitlines())
        self.assertTrue(Path(first["cwd"]).exists())
        self.assertIn(str(Path(first["cwd"]).parent), second["settings"]["sandbox"]["filesystem"]["denyRead"])

    def test_podman_only_where_the_case_asks_for_it(self):
        for extra in ({}, {"podman": True}):
            self.write_case(**extra)
            self.run_eval("--variant", "outcome-oriented")
            run = json.loads((self.t / "plan.json.settings").read_text().splitlines()[-1])
            self.assertEqual("podman *" in run["settings"]["sandbox"]["excludedCommands"], bool(extra))
            self.assertEqual("Bash(podman:*)" in run["argv"], bool(extra))
            time.sleep(1)

    def test_odd_records_do_not_cost_the_run(self):
        self.run_eval("--variant", "outcome-oriented", plan={"default": "odd-records"})
        self.assertEqual(self.outcomes(), ["success"])
        self.assertEqual(self.results[0]["agent"]["behaviour"]["reviewers"], 1)

    def test_cli_upgrade_during_an_experiment_stops_it(self):
        r = self.run_eval("--variant", "outcome-oriented", "--runs", "3", plan={"default": "updated-meanwhile"})
        self.assertEqual((r.returncode, self.outcomes()), (1, ["success"]))
        self.assertIn("0.0.0 (fake) → 0.0.1 (fake)", r.stdout)
        (self.t / "plan.json.version").write_text("0.0.0")
        r = self.run_eval("--resume", str(self.out))
        self.assertEqual((r.returncode, self.outcomes()), (0, ["success"] * 3), r.stderr)

    def test_infrastructure_failure_is_kept_and_replaced(self):
        self.run_eval("--variant", "outcome-oriented", plan={"default": "api-error-once"})
        self.assertEqual(self.outcomes(), ["infra_failure", "success"])
        self.assertIn("API error 529", (self.out / "report.md").read_text())
        self.assertIn("Not counted above", (self.out / "summary.md").read_text())

    def test_usage_limit_stops_at_once_and_resume_finishes(self):
        r = self.run_eval("--variant", "outcome-oriented", "--runs", "3", plan={"default": "limit"})
        self.assertEqual((r.returncode, self.outcomes()), (1, ["infra_failure"]))  # no retry, no further runs
        self.assertIn("usage limit", self.results[0]["outcome"]["reason"])
        self.assertIn("resets 3:45pm", r.stdout)
        self.assertIn(f"--resume {self.out}", r.stdout)
        r = self.run_eval("--resume", str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.outcomes(), ["infra_failure"] + ["success"] * 3)

    def test_usage_limit_is_seen_when_the_run_carries_on(self):
        # The final commit would pass, but a blocked reviewer means the variant didn't run as designed.
        for mode in ("limit-event", "limit-in-subagent"):
            with self.subTest(mode):
                r = self.run_eval("--variant", "outcome-oriented", plan={"default": mode})
                self.assertEqual((r.returncode, self.outcomes()), (1, ["infra_failure"]))
                self.assertIn("usage limit", self.results[0]["outcome"]["reason"])
            time.sleep(1)

    def test_no_usage_limit_when_credits_cover_it_or_the_agent_only_mentions_one(self):
        for mode in ("limit-on-credits", "talks-about-limits"):
            with self.subTest(mode):
                self.run_eval("--variant", "outcome-oriented", plan={"default": mode})
                self.assertEqual(self.outcomes(), ["success"])
            time.sleep(1)

    def test_api_error_without_a_status_is_infrastructure(self):
        self.run_eval("--variant", "outcome-oriented", "--retry-infra", "0", plan={"default": "signed-out"})
        self.assertEqual(self.outcomes(), ["infra_failure"])
        self.assertIn("Not logged in", self.results[0]["outcome"]["reason"])

    def test_wrong_answer_and_unloaded_variant_are_told_apart(self):
        self.run_eval("--variant", "outcome-oriented", plan={"default": "wrong"})
        self.assertEqual(self.results[0]["outcome"], {"class": "agent_failure", "reason": "failed criteria"})
        time.sleep(1)
        self.run_eval("--variant", "outcome-oriented", "--retry-infra", "0", plan={"default": "wrong-plugin"})
        self.assertEqual(self.outcomes(), ["infra_failure"])
        self.assertIn("why it did not load", self.results[0]["outcome"]["reason"])

    def test_broken_grader_is_inconclusive(self):
        self.write_case(graders=[{"name": "g", "run": "no-such-command-xyz"}])
        self.run_eval("--variant", "outcome-oriented")
        self.assertEqual(self.outcomes(), ["inconclusive"])

    def test_timeout_is_the_agents_failure_and_leaves_no_process(self):
        self.write_case(timeout_minutes=0.03)
        self.run_eval("--variant", "outcome-oriented", plan={"default": "hang"})
        self.assertEqual(self.results[0]["outcome"]["reason"], "hit the time limit")
        pid = (self.t / "plan.json.child").read_text()
        stat = Path(f"/proc/{pid}/stat")
        if Path("/proc").is_dir():
            self.assertTrue(not stat.exists() or stat.read_text().split()[2] == "Z")

    def test_a_timed_out_run_has_tokens_but_no_known_cost(self):
        self.write_case(timeout_minutes=0.08)
        self.run_eval("--variant", "outcome-oriented", plan={"default": "hang-after-work"})
        a = self.results[0]["agent"]
        self.assertEqual((a["cost_usd"], a["tokens"]["output"], a["tokens"]["input"]), (None, 300, 30))
        self.assertIn("no known cost: outcome-oriented 1", (self.out / "report.md").read_text())
        self.results = None
        self.write_case(timeout_minutes=0.03)
        time.sleep(1)
        self.run_eval("--variant", "outcome-oriented", plan={"default": "hang"})  # killed before it wrote any session file
        self.assertIsNone(self.results[0]["agent"]["tokens"])
        self.assertRegex((self.out / "summary.md").read_text(), r"\| None \| None \| None \|")

    def test_outage_stops_and_resume_finishes(self):
        r = self.run_eval("--variant", "outcome-oriented", "--runs", "2", plan={"default": "crash"})
        self.assertEqual((r.returncode, self.outcomes()), (1, ["infra_failure"] * 3), r.stdout + r.stderr)
        (self.out / "run-004").mkdir()  # as left by a killed harness
        r = self.run_eval("--resume", str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.outcomes()[3:], ["success"] * 2)
        self.assertIn("2 of 2 planned runs usable, 3 not counted, 1 interrupted", (self.out / "report.md").read_text())
        (self.case / "prompt.md").write_text("something else")
        self.assertIn("toy", self.run_eval("--resume", str(self.out)).stderr)

    def test_a_run_stopped_while_grading_is_graded_on_resume_without_a_new_agent(self):
        for sig in (signal.SIGKILL, signal.SIGINT):
            with self.subTest(sig.name):
                grading = self.t / f"grading-{sig.name}"
                self.write_case(graders=[{"name": "criteria", "dimension": "acceptance", "copy": {"graders/hidden.py": "hidden.py"},
                                          "run": f"[ -e {grading} ] || {{ touch {grading}; sleep 3; exit 1; }}; {sys.executable} hidden.py"}])
                (self.t / "plan.json.count").unlink(missing_ok=True)
                (self.t / "plan.json.version").write_text("0.0.0")
                p = self.start("--variant", "outcome-oriented", plan={"default": "review-fixes"})
                deadline = time.time() + 30
                while not grading.exists() and time.time() < deadline:
                    time.sleep(0.05)
                p.send_signal(sig)
                p.communicate()
                out = sorted((self.t / "out").glob("2*"))[-1]
                self.assertFalse((out / "run-001/result.json").exists())
                (self.t / "plan.json.version").write_text("0.0.1")  # grading needs no particular CLI
                r = self.run_eval("--resume", str(out), plan={"default": "review-fixes"})
                self.assertEqual((r.returncode, self.outcomes()), (0, ["success"]), r.stderr)
                self.assertEqual((self.t / "plan.json.count").read_text(), "1")
                self.assertFalse(self.results[0]["pre_review_grade"]["passed_required"])
                self.assertEqual(self.results[0]["agent"]["cost_usd"], 2.0)
                self.assertIn("1 of 1 planned runs usable, 0 not counted, 0 interrupted", (out / "report.md").read_text())
                self.assertEqual(list((self.t / "work").iterdir()), [])  # a later run could find the solution there
                self.assertEqual({p.name for p in (out / "run-001").iterdir() if "grade" not in p.name},
                                 {"agent-code.bundle", "result.json", "session", "transcript.jsonl"})
            time.sleep(1)

    def test_resume_writes_the_report_a_stop_just_after_grading_left_out(self):
        self.run_eval("--variant", "outcome-oriented")
        for name in ("report.md", "summary.md"):
            (self.out / name).unlink()
        saved = self.out / "run-001/ungraded.json"
        saved.write_text(json.dumps({"rec": {}, "commits": {}, "leftovers": []}))
        r = self.run_eval("--resume", str(self.out))
        self.assertEqual((r.returncode, self.outcomes()), (0, ["success"]), r.stderr)
        self.assertTrue((self.out / "report.md").exists() and not saved.exists())

    def test_resume_after_grading_still_refuses_another_cli_for_the_remaining_runs(self):
        grading = self.t / "grading"
        self.write_case(graders=[{"name": "g", "run": f"[ -e {grading} ] || {{ touch {grading}; sleep 3; }}"}])
        p = self.start("--variant", "outcome-oriented", "--runs", "2")
        deadline = time.time() + 30
        while not grading.exists() and time.time() < deadline:
            time.sleep(0.05)
        p.kill()
        p.communicate()
        (self.t / "plan.json.version").write_text("0.0.1")
        r = self.run_eval("--resume", str(sorted((self.t / "out").glob("2*"))[-1]))
        self.assertIn("0.0.0 (fake) → 0.0.1 (fake)", r.stderr)
        self.assertEqual((r.returncode, self.outcomes()), (1, ["success"]))

    def test_a_run_whose_commits_cannot_be_saved_is_still_graded(self):
        self.git("checkout", "-q", "-b", "later", self.base)
        self.git("commit", "-q", "--allow-empty", "-m", "newer base")
        self.write_case(base_commit=self.git("rev-parse", "HEAD"))
        r = self.run_eval("--variant", "outcome-oriented", plan={"default": "only-a-branch"})
        self.assertIn("couldn't save the agent's commits", r.stdout)
        self.assertEqual(self.results[0]["outcome"], {"class": "agent_failure", "reason": "failed criteria"})

    def test_an_agent_that_applies_fixes_is_not_a_review(self):
        self.run_eval("--variant", "outcome-oriented", plan={"default": "fix-agent"})
        self.assertEqual(self.results[0]["agent"]["review_dispatches"], 0)

    def reviewed_run(self, *options):
        """A finished run whose review turned 41 into 42."""
        self.run_eval("--variant", "outcome-oriented", *options, plan={"default": "review-fixes"})
        self.assertEqual(self.outcomes(), ["success"])
        time.sleep(1)  # output directories are named to the second
        return self.out / "run-001", self.results[0]

    def test_replay_starts_from_the_code_before_review(self):
        source, old = self.reviewed_run("--keep", "--work-dir", str(self.t / "earlier-work"))
        self.assertTrue(Path(old["fixture"]).is_dir())
        self.write_case(setup=[f'echo "[$GH_TOKEN]" >> {self.t / "tokens"}'])
        r = self.run_eval("--review-from", str(source), "--variant", "outcome-oriented", "--variant", "adaptive-reviews", "--keep",
                          "--out", str(self.t / "elsewhere"), plan={"default": "replay-misses", "This choice is yours": "replay-fixes"})
        self.assertEqual(r.returncode, 0, r.stderr)
        out = next((self.t / "elsewhere").glob("2*"))
        results = [json.loads(p.read_text()) for p in sorted(out.glob("run-*/result.json"))]
        self.assertEqual(len(results), 2)
        before, after = old["pre_review_grade"]["result_commit"], old["grade"]["result_commit"]
        for x in results:
            self.assertEqual(x["case"], f"toy@{source.parent.name}-run-001")
            self.assertEqual((x["pre_review_grade"]["result_commit"], x["pre_review_grade"]["passed_required"]), (before, False))
            work = Path(x["fixture"]) / "repo"
            has = lambda sha: subprocess.run(["git", "-C", str(work), "cat-file", "-e", sha], capture_output=True).returncode == 0
            self.assertTrue(has(before))
            self.assertFalse(has(after))  # the reviewed code would be the answer
            show = lambda repo, *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(show(work, "rev-parse", "--abbrev-ref", "HEAD"), "toy-implementation")
            self.assertEqual(show(work, "rev-parse", "--abbrev-ref", "@{u}"), "origin/toy-implementation")
            self.assertEqual(show(work.parent / "origin.git", "rev-parse", "toy-implementation"), before)  # it says the branch is pushed
            for f in (*(work / ".git").rglob("*"), *(work.parent / "origin.git").rglob("*")):  # nor may git say where it came from
                self.assertFalse(f.is_file() and any(s in f.read_bytes() for s in (b".bundle", b"refs/ks-eval", str(out).encode())), f)
        for run in map(json.loads, (self.t / "plan.json.settings").read_text().splitlines()[-2:]):
            prompt = run["argv"][run["argv"].index("-p") + 1]
            self.assertTrue(prompt.startswith("do it"))
            self.assertIn("`toy-implementation`", prompt)
            self.assertIn("`origin/main`", prompt)
            self.assertNotIn("whole diff", prompt)  # how much to review is up to the variant
            hidden = run["settings"]["sandbox"]["filesystem"]["denyRead"]
            self.assertIn(str(source.parent.parent), hidden)  # with the experiments next to it
            self.assertIn(old["fixture"], hidden)  # the checkout it kept has the reviewed code
        self.assertEqual(set((self.t / "tokens").read_text().split()), {"[]"})  # setup runs beside code an agent wrote
        text = (out / "report.md").read_text()
        self.assertIn(f"| {before[:12]} | {source} | fail: criteria |", text)
        self.assertIn("starts from the same finished code", text)
        self.assertIn("a replay has no implement stage", text)

    def test_replay_shows_whether_review_fixed_it(self):
        source, _ = self.reviewed_run()
        for mode, outcome, same in (("replay-fixes", "success", None), ("replay-misses", "agent_failure", True)):
            with self.subTest(mode):
                self.run_eval("--review-from", str(source), "--variant", "outcome-oriented", plan={"default": mode})
                x = self.results[0]
                self.assertEqual((x["outcome"]["class"], x["pre_review_grade"].get("same_tree_as_final")), (outcome, same))
                b, text = x["agent"]["behaviour"], (self.out / "report.md").read_text()
                self.assertEqual((b["reviewers"], b["cost_by_stage"]["implement"], b["edits_after_first_review"]), (1, 0, int(mode == "replay-fixes")))
                report.remeasure(self.out)
                self.assertEqual(json.loads((self.out / "run-001/result.json").read_text())["agent"]["behaviour"], b)
                self.assertEqual("Review itself did turn failing code into passing code" in text, mode == "replay-fixes")
            time.sleep(1)
        m = json.loads((self.out / "manifest.json").read_text())
        m["cases"] |= {str(i): copy.deepcopy(next(iter(m["cases"].values()))) for i in range(4)}
        text = report.build_report(m, self.results)
        self.assertIn("1 ticket(s) with 5 starting points", text)
        self.assertIn("not how the effect varies across tickets", text)
        self.assertIn("paired within starting point and repetition", text)
        self.assertIn("| by starting point |", text)

    def test_replay_stopped_while_grading_is_graded_on_resume(self):
        source, _ = self.reviewed_run()
        mark = self.t / "mark"
        # Grading the starting code is the first use of the grader; the harness is killed in the second.
        self.write_case(graders=[{"name": "criteria", "copy": {"graders/hidden.py": "hidden.py"}, "run":
                                  f"echo x >> {mark}; [ $(wc -l < {mark}) != 2 ] || {{ sleep 3; exit 1; }}; {sys.executable} hidden.py"}])
        (self.t / "plan.json.count").unlink()
        p = self.start("--review-from", str(source), "--variant", "outcome-oriented", plan={"default": "replay-fixes"})
        deadline = time.time() + 30
        while not (mark.exists() and mark.read_text().count("x") == 2) and time.time() < deadline:
            time.sleep(0.05)
        p.kill()
        p.communicate()
        out = sorted((self.t / "out").glob("2*"))[-1]
        self.assertFalse((out / "run-001/result.json").exists())
        r = self.run_eval("--resume", str(out))
        self.assertEqual((r.returncode, self.outcomes()), (0, ["success"]), r.stderr)
        self.assertFalse(self.results[0]["pre_review_grade"]["passed_required"])
        self.assertEqual((self.t / "plan.json.count").read_text(), "1")

    def test_replay_refuses_before_paying(self):
        source, _ = self.reviewed_run()
        (self.t / "plan.json.count").unlink()
        def refused(why, *sources):
            for mode in ("--dry-run", "--retry-infra=0", "--check-case"):
                r = self.run_eval(*(a for s in sources for a in ("--review-from", str(s))), "--variant", "outcome-oriented", mode)
                self.assertIn(why, r.stderr, mode)
                self.assertNotIn("Traceback", r.stderr)
        refused("given twice", source, source)
        refused("isn't a finished run", self.t)
        for mode in ("--dry-run", "--retry-infra=0"):  # the file compares variants that this command leaves out
            r = self.run_eval("--review-from", str(source), "--experiment", str(RUN.parent / "experiments/adaptive-2x2.json"),
                              "--variant", "outcome-oriented", "--variant", "adaptive-reviews", mode)
            self.assertIn("aren't in this experiment: adaptive-delegation", r.stderr)
        saved = (source / "agent-code.bundle").read_bytes()
        for damaged in (b"nonsense", saved[:-30]):
            (source / "agent-code.bundle").write_bytes(damaged)
            r = self.run_eval("--review-from", str(source), "--variant", "outcome-oriented")
            self.assertIn("agent-code.bundle can't be read", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        (source / "agent-code.bundle").write_bytes(saved)
        manifest = source.parent / "manifest.json"
        text = manifest.read_text()
        manifest.write_text(text.replace(json.loads(text)["cases"]["toy"]["dir"], str(self.t / "moved")))
        refused("its case can't be loaded", source)
        manifest.write_text(text)
        self.write_case(graders=[{"name": "g", "run": "no-such-command-xyz"}])
        r = self.run_eval("--review-from", str(source), "--variant", "outcome-oriented")
        self.assertIn("graders that can't run: g", r.stderr)
        self.assertFalse((self.t / "plan.json.count").exists())  # no agent started
        self.write_case()
        time.sleep(1)
        self.run_eval("--variant", "outcome-oriented")  # nothing was reviewed in this one
        refused("no saved code from before a review", self.out / "run-001")
        time.sleep(1)
        self.run_eval("--review-from", str(source), "--variant", "outcome-oriented", plan={"default": "replay-fixes"})
        refused("is itself a replay", self.out / "run-001")

    def test_check_and_dry_run_of_a_replay_start_no_agent(self):
        source, _ = self.reviewed_run()
        (self.t / "plan.json.count").unlink()
        r = self.run_eval("--review-from", str(source), "--check-case")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("before review: criteria=fail\n  not met: returns 42", r.stdout)
        r = self.run_eval("--review-from", str(source), "--variant", "outcome-oriented", "--dry-run")
        self.assertIn(f"toy@{source.parent.name}-run-001 / outcome-oriented", r.stdout)
        self.assertFalse((self.t / "plan.json.count").exists())
        self.assertEqual(list((self.t / "work").iterdir()), [])

    def test_check_case(self):
        self.write_case(reference_repos=[{"name": "ref", "repo": str(self.t / "repo"), "commit": self.base}])
        self.assertEqual(self.run_eval("--check-case").returncode, 0)
        self.assertEqual([p.name for p in (self.t / "out").glob("check-*/*") if p.is_dir()], [])  # only logs are left
        self.write_case(graders=[{"name": "always", "run": "true"}])
        time.sleep(1)  # output directories are named to the second
        r = self.run_eval("--check-case")
        self.assertEqual(r.returncode, 1)
        self.assertIn("can't detect a failure", r.stdout)

    def test_reference_repo_has_no_later_commits(self):
        self.write_case(reference_repos=[{"name": "ref", "repo": str(self.t / "repo"), "commit": self.base}])
        self.run_eval("--variant", "outcome-oriented", "--keep")
        log = subprocess.run(["git", "-C", str(Path(self.results[0]["fixture"]) / "ref"), "log", "--all", "--format=%s"], capture_output=True, text=True)
        self.assertEqual(log.stdout.split(), ["base"])


if __name__ == "__main__":
    unittest.main()
