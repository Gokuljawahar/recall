import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from recall import engine, report  # noqa: E402
from recall.git import Commit, Repo  # noqa: E402
from recall.trace import Session, exposed_commits, trace, when  # noqa: E402

T0 = datetime(2026, 12, 23, tzinfo=timezone.utc)


def t(minutes):
    return T0 + timedelta(minutes=minutes)


def session(sid, reads=(), wrote=(), commits=None):
    return Session(sid, "agent-" + sid, "", T0, [(t(m), mid, "memory_search") for m, mid in reads],
                   [(t(m), mid, "text " + mid) for m, mid in wrote], commits or {})


def commit(sha, conv, minute):
    return Commit(sha, "", t(minute), sha, conv, [])


class Trace(unittest.TestCase):
    def test_nanoseconds(self):
        self.assertEqual(when("2026-12-23T02:46:57.273914812Z").microsecond, 273914)
        self.assertEqual(when("2026-12-23T02:46:57.25Z").microsecond, 250000)
        self.assertEqual(when("2026-12-23T02:46:57Z").microsecond, 0)

    def test_reader_and_bystander(self):
        exposed, _ = trace("M", [session("a", [(1, "M")]), session("b", [(1, "other")])])
        self.assertEqual(set(exposed), {"a"})

    def test_second_hand(self):
        exposed, derived = trace("M", [session("a", [(1, "M")], [(2, "D")]), session("b", [(3, "D")])])
        self.assertEqual((exposed["a"].hop, exposed["b"].hop), (1, 2))
        self.assertEqual(set(derived), {"D"})

    def test_memory_saved_before_the_read_is_not_derived(self):
        _, derived = trace("M", [session("a", [(5, "M")], [(2, "D")])])
        self.assertEqual(derived, {})

    def test_writer_is_exposed_from_the_start(self):
        exposed, _ = trace("M", [session("w", wrote=[(4, "M")])])
        self.assertEqual(exposed["w"].at, T0)

    def test_earliest_exposure_wins(self):
        sessions = [session("a", [(1, "M")], [(2, "D")]), session("b", [(3, "D"), (9, "M")])]
        self.assertEqual(trace("M", sessions)[0]["b"].at, t(3))

    def test_cycle_ends(self):
        sessions = [session("a", [(1, "M"), (6, "E")], [(2, "D")]), session("b", [(3, "D")], [(4, "E")])]
        self.assertEqual(set(trace("M", sessions)[0]), {"a", "b"})

    def test_commit_before_the_read_is_not_exposed(self):
        exposed, _ = trace("M", [session("a", [(5, "M")])])
        hits = exposed_commits(exposed, [commit("early", "a", 2), commit("late", "a", 7), commit("other", "z", 7)])
        self.assertEqual([c.sha for c, _ in hits], ["late"])


class Repair(unittest.TestCase):
    CHECK = "grep -l WRONG *.txt 2>/dev/null | sed 's/$/: still wrong/' | grep . && exit 1; exit 0"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for a in (["init", "-q", "-b", "main"], ["config", "user.name", "T"], ["config", "user.email", "t@example.com"]):
            subprocess.run(["git", *a], cwd=self.dir, check=True)
        (self.dir / "a.txt").write_text("WRONG\n")
        subprocess.run("git add -A && git commit -q -m one", shell=True, cwd=self.dir, check=True)
        self.repo = Repo(str(self.dir))
        self.probe = engine.Probe(self.repo, self.CHECK)
        self.plan = engine.Plan("R-1", "m", "wrong <b>", "right", "w", "c", "2026-12-23T00:00:00")
        self.plan.verdicts = [engine.Verdict("abc", "one", "x", "s", "", 1, "m", "memory_search", "2026-12-23T00:00:00",
                                             engine.DEFECTIVE, {"a.txt": "still wrong"}, ["a.txt"])]

    def fix(self, command, test=None):
        return engine.repair(self.repo, self.plan, self.probe, command, test)

    def test_good_fix_is_committed_on_its_own_branch(self):
        out = self.fix("sed -i s/WRONG/RIGHT/ a.txt", "grep RIGHT a.txt")
        self.assertTrue(out["ok"], out)
        self.assertEqual((self.dir / "a.txt").read_text(), "WRONG\n")     # main is left alone
        self.assertEqual(self.repo("show", "recall/R-1:a.txt"), "RIGHT\n")

    def test_bad_fixes_leave_no_branch(self):
        for command, test, why in (("true", None, "changed nothing"), ("echo x >> a.txt", None, "Still wrong"),
                                   ("sed -i s/WRONG/R/ a.txt; touch b", None, "outside the recall"),
                                   ("exit 3", None, "fixer failed"), ("sed -i s/WRONG/R/ a.txt", "false", "Tests fail")):
            out = self.fix(command, test)
            self.assertFalse(out["ok"])
            self.assertIn(why, out["why"])
            self.assertNotIn("recall/", self.repo("branch", "--list"))

    def test_broken_check_stops_the_recall(self):
        for command in ("exit 127", "exit 1"):
            with self.assertRaises(engine.RecallError):
                engine.Probe(self.repo, command).at("HEAD")

    def test_report_escapes(self):
        self.assertIn("wrong &lt;b&gt;", report.render(self.plan))


if __name__ == "__main__":
    unittest.main()
