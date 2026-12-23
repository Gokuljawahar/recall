import contextlib
import io
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from recall import cli, engine, meko, report  # noqa: E402
from recall.git import Commit, Repo  # noqa: E402
from recall.meko import MekoError  # noqa: E402
from recall.trace import Session, add_unfiled, exposed_commits, trace, unlinked, when  # noqa: E402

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


class FakeMeko:
    """The call log and memory list, two calls or memories to a page."""
    datapack = "pack"

    def __init__(self, calls=(), memories=(), ours=(), promoted=(), replies=None):
        self.calls, self.memories, self.ours = list(calls), list(memories), ours
        self.promoted, self.replies = list(promoted), replies or {}

    def rest(self, path, **q):
        if path == "/calls":
            rows = [c for c in sorted(self.calls, key=lambda c: -c["id"]) if c["id"] < q.get("before", 10**9)]
            return {"calls": rows[:2], "more": len(rows) > 2}
        if path.startswith("/calls/"):
            return {"reply": self.replies[int(path.split("/")[-1])]}
        kind = path[1:].replace("-", "_")
        rows, start = {"memories": self.memories, "promoted_memories": self.promoted}[kind], (q["page"] - 1) * 2
        return {kind: rows[start:start + 2], "total_pages": (len(rows) + 1) // 2}

    def tool(self, name, /, **args):
        assert name == "conversation_get", name
        return {"metadata": {engine.SESSION_MARK: True} if args["conversation_id"] in self.ours else None}


def call(n, minute, conv, agent, *ids, tool="memory_search"):
    return {"id": n, "at": t(minute).isoformat(), "conversation_id": conv, "agent_id": agent, "tool": tool,
            "steps": [{"step": tool, "ids": list(ids)}]}


def memory(mid, minute, conv, agent):
    return {"id": mid, "created_at": t(minute).isoformat(), "conversation_id": conv, "agent_id": agent, "data": mid}


class Unlinked(unittest.TestCase):
    """An agent that reads under the wrong conversation_id must never be missed silently."""

    def look(self, sessions, commits, calls=(), memories=(), ours=()):
        meko = FakeMeko(calls, memories, ours)
        sessions = add_unfiled(meko, sessions)
        exposed, derived = trace("M", sessions)
        rows = unlinked("M", exposed, derived, commits, sessions, lambda s: engine.started_by_recall(meko, s))
        return exposed, derived, [(e.session.agent, why, [c.sha for c in maybe]) for e, why, maybe in rows]

    def test_no_id(self):
        _, _, rows = self.look([session("a")], [commit("early", "a", 1), commit("late", "a", 9)],
                               [call(1, 5, "", "agent-a", "M")])
        self.assertEqual(rows, [("agent-a", "gave no conversation_id", ["late"])])

    def test_unknown_id_under_another_agent_name(self):
        _, _, rows = self.look([session("a")], [commit("late", "a", 9)], [call(1, 5, "madeup", "claude_code:x", "M")])
        self.assertEqual(rows, [("claude_code:x", "gave a conversation_id that Meko does not know", ["late"])])

    def test_agents_own_conversation(self):
        _, _, rows = self.look([session("own", [(5, "M")]), session("a")], [commit("late", "a", 9)])
        self.assertEqual(rows[0][1:], ("used a conversation that `recall session` did not start", ["late"]))

    def test_id_of_an_earlier_session(self):
        old, new = session("old", [(5, "M")]), session("new")
        old.agent = new.agent = "cursor"
        new.started = t(3)
        commits = [commit("first", "old", 2), commit("late", "new", 9)]
        self.assertEqual(self.look([old, new], commits)[2],
                         [("cursor", "used the conversation_id of an earlier session", ["late"])])
        new.started = t(7)          # opened after the read, so the read was not this session's
        self.assertEqual(self.look([old, new], commits)[2], [])

    def test_recall_session_without_commits_is_fine(self):
        _, _, rows = self.look([session("a", [(1, "M")]), session("b")], [commit("x", "b", 9)], ours=("a",))
        self.assertEqual(rows, [])

    def test_trace_passes_through_an_unknown_session(self):
        exposed, derived, rows = self.look(
            [session("w", wrote=[(1, "M")]), session("b", [(8, "D")])], [commit("w1", "w", 2), commit("late", "b", 9)],
            [call(1, 1, "w", "agent-w", "x"), call(2, 5, "madeup", "z", "M"), call(3, 8, "b", "agent-b", "D")],
            [memory("M", 1, "w", "agent-w"), memory("other", 1, "w", "agent-w"), memory("D", 6, "madeup", "z")])
        self.assertEqual((set(exposed), set(derived)), ({"w", "madeup", "b"}, {"other", "D"}))
        self.assertEqual((exposed["b"].memory, exposed["b"].hop), ("D", 2))
        self.assertEqual(rows, [("z", "gave a conversation_id that Meko does not know", [])])

    def test_logged_read_is_not_added_twice(self):
        a = session("a", [(5, "M")])
        add_unfiled(FakeMeko([call(1, 5, "a", "agent-a", "M"), call(2, 6, "a", "agent-a", "M")]), [a])
        self.assertEqual(len(a.reads), 2)

    def test_commit_hook_warns_only_when_no_search_reached_the_session(self):
        now = {"conversation": "s", "agent": "a", "started": t(0).isoformat()}
        cases = (([call(1, 1, "", "a")], True), ([call(1, 1, "own", "a")], True),
                 ([call(1, 1, "", "a"), call(2, 2, "s", "a")], False),      # it reached the session once
                 ([call(1, 1, "ours", "b")], False), ([], False),            # another agent's session, no search
                 ([call(1, -5, "", "a")], False))                            # before this session
        for calls, warns in cases:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                cli.warn_unlinked(FakeMeko(calls, ours=("ours",)), now)
            self.assertEqual("conversation_id=s" in err.getvalue(), warns, calls)

    def test_listing_memories_is_not_a_silent_read(self):
        ms = [memory("M", 1, "w", "agent-w")]
        commits = [commit("early", "a", 2), commit("late", "a", 9)]
        for tool in ("memory_get_all", "memory_get_by_id"):
            exposed, _, rows = self.look([session("w"), session("a")], commits, [call(1, 5, "a", "agent-a", tool=tool)], ms, ours=("w",))
            self.assertNotIn("a", exposed)           # it may have seen it, which is not proof
            self.assertEqual([(who, maybe) for who, _, maybe in rows], [("agent-a", ["late"])])
            self.assertIn(tool, rows[0][1])

    def test_listing_that_could_not_show_the_memory(self):
        newer = [memory(f"n{i}", 2, "x", "agent-x") for i in range(20)]
        for ms, minute in (([memory("M", 1, "w", "agent-w"), *newer], 5),     # pushed out of the newest 20
                           ([memory("M", 7, "w", "agent-w")], 5)):            # not saved yet
            _, _, rows = self.look([session("w"), session("x"), session("a")], [commit("late", "a", 9)],
                                   [call(1, minute, "a", "agent-a", tool="memory_get_all")], ms, ours=("w",))
            self.assertEqual(rows, [])

    def test_listing_after_a_search_adds_nothing(self):
        _, _, rows = self.look([session("w"), session("a")], [commit("late", "a", 9)],
                               [call(1, 4, "a", "agent-a", "M"), call(2, 5, "a", "agent-a", tool="memory_get_all")],
                               [memory("M", 1, "w", "agent-w")], ours=("w",))
        self.assertEqual(rows, [])

    def test_saving_after_a_listing_is_reported(self):
        ms = [memory("M", 1, "w", "agent-w")]
        sessions = [session("w", wrote=[(1, "M")]), session("a")]
        _, _, rows = self.look(sessions, [commit("w1", "w", 3)], [call(1, 5, "a", "agent-a", tool="memory_get_all")],
                               [*ms, memory("E", 6, "a", "agent-a")], ours=("a",))
        self.assertIn("saved 1 memory afterwards", rows[0][1])

    def test_listing_a_derived_memory(self):
        newer = [memory(f"n{i}", 2, "x", "agent-x") for i in range(20)]      # M itself is out of the list
        _, derived, rows = self.look([session("w"), session("x"), session("a")], [commit("late", "a", 9)],
                                     [call(1, 5, "a", "agent-a", tool="memory_get_all")],
                                     [memory("M", 1, "w", "agent-w"), *newer, memory("D", 3, "w", "agent-w")], ours=("w",))
        self.assertEqual(set(derived), {"D"})
        self.assertEqual([maybe for _, _, maybe in rows], [["late"]])

    def test_listing_without_an_id(self):
        _, _, rows = self.look([session("w"), session("a")], [commit("late", "a", 9)],
                               [call(1, 5, "", "agent-a", tool="memory_get_all")], [memory("M", 1, "w", "agent-w")], ours=("w",))
        self.assertEqual([(who, maybe) for who, _, maybe in rows], [("agent-a", ["late"])])

    def test_commit_hook_warns_about_listing(self):
        now = {"conversation": "s", "agent": "a", "started": t(0).isoformat()}
        listing = call(1, 1, "s", "a", tool="memory_get_all")
        for calls, warns in (([listing], True), ([listing, call(2, 2, "s", "a")], False)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                cli.warn_unlinked(FakeMeko(calls), now)
            self.assertEqual("memory_get_all" in err.getvalue(), warns)

    def test_report_says_so(self):
        plan = engine.Plan("R-1", "m", "w", "r", "w", "c", "2026-12-23T00:00:00")
        self.assertNotIn("Not fully traced", report.render(plan))
        plan.unlinked = [{"session": "x", "agent": "<z>", "why": "gave no conversation_id", "at": "2026-12-23T00:00:00",
                          "commits": [{"sha": "a" * 40, "subject": "Add <b>", "findings": {"x.py": "is <i>"}}]}]
        page = report.render(plan)
        self.assertIn("Not fully traced", page)
        self.assertIn("&lt;z&gt; gave no conversation_id", page)
        self.assertIn("Add &lt;b&gt;", page)
        self.assertIn("is &lt;i&gt;", page)
        self.assertEqual(plan.suspect, {"a" * 40})


def promoted(mid, minute, at, conv="w", agent="agent-w"):
    return {**memory(mid, minute, conv, agent), "promoted_to_kb_at": t(at).isoformat()}


class Promoted(unittest.TestCase):
    """Once a memory is promoted, searches return it from the knowledge base and Meko logs no ids for it."""

    def look(self, calls, rows=(), replies=None):
        meko = FakeMeko(calls, promoted=rows or [promoted("M", 1, 3)], replies=replies)
        commits = [commit("early", "a", 4), commit("late", "a", 9)]
        sessions = add_unfiled(meko, [session("w"), session("a")])
        exposed, derived = trace("M", sessions)
        found = unlinked("M", exposed, derived, commits, sessions, lambda s: True)
        return exposed, [c.sha for c, _ in exposed_commits(exposed, commits)], [(why, [c.sha for c in m]) for _, why, m in found]

    @staticmethod
    def kb(minute, tool="context_search", n=1, **more):
        return {**call(1, minute, "a", "agent-a", tool=tool), "kb_n": n, **more}

    def test_possible_reader_is_reported(self):
        for tool in ("context_search", "knowledgebase_search"):
            exposed, traced, found = self.look([self.kb(5, tool)])
            self.assertNotIn("a", exposed)
            self.assertEqual((traced, found[0][1]), ([], ["late"]))
            self.assertIn("which shared knowledge", found[0][0])

    def test_search_that_could_not_return_it(self):
        self.assertEqual(self.look([self.kb(5, n=0)])[2], [])      # nothing came from shared knowledge
        self.assertEqual(self.look([self.kb(2)])[2], [])           # not promoted yet

    def test_kept_contents_make_it_exact(self):
        def rows(mid):
            return [{"id": "chunk", "metadata_filters": {"source": "memory", "memory_id": mid}}, {"id": "file"}]
        for tool, reply in (("context_search", lambda mid: {"results": {"knowledge_base": rows(mid), "memory": []}}),
                            ("knowledgebase_search", lambda mid: {"results": rows(mid)}),
                            ("memory_get_all", lambda mid: {"promoted_memories": [{"id": mid}]})):
            asked = [self.kb(5, tool, has_contents=True)]
            exposed, traced, found = self.look(asked, replies={1: json.dumps(reply("M"))})
            self.assertEqual((exposed["a"].tool, traced, found), (tool, ["late"], []))
            exposed, traced, found = self.look(asked, replies={1: json.dumps(reply("another"))})
            self.assertEqual((set(exposed), traced, found), ({"w"}, [], []))      # proven not to have read it

    def test_contents_cut_short_fall_back_to_possible(self):
        _, _, found = self.look([self.kb(5, has_contents=True)], replies={1: '{"results": {"knowl'})
        self.assertEqual(found[0][1], ["late"])

    def test_listing_before_and_after_promotion(self):
        for minute in (2, 5):
            self.assertTrue(self.look([self.kb(minute, "memory_get_all", n=0)])[2])
        self.assertTrue(self.look([self.kb(2, "memory_get_by_id", n=0)])[2])
        self.assertEqual(self.look([self.kb(5, "memory_get_by_id", n=0)])[2], [])      # Meko refuses it by then

    def test_find_the_promoted_memory(self):
        meko = FakeMeko(promoted=[promoted("M", 1, 3)])
        meko.tool = mock.Mock(side_effect=MekoError("memory_get_by_id: not_found"))
        self.assertEqual(engine.get_memory(meko, "M"), {"memory": "M", "agent_id": "agent-w", "run_id": "w"})
        with self.assertRaisesRegex(MekoError, "not_found"):
            engine.get_memory(meko, "missing")


class Correct(unittest.TestCase):
    def rewrite(self, inserted=True, error="memory_update: memory_is_promoted"):
        log = []

        class Meko:
            datapack = "pack"

            def tool(self, name, /, **args):
                log.append((name, args.get("text") or args.get("memory_ids")))
                if name == "memory_update" and error:
                    raise MekoError(error)
                return {"results": [{"id": "new"}], "inserted_ids": ["new"] if inserted else [], "updated_ids": []}

            def delete_promoted(self, mid):
                log.append(("delete", mid))

        plan = engine.Plan("R-1", "old", "wrong", "right", "w", "c", "2026-12-23T00:00:00")
        try:
            engine.rewrite(Meko(), plan, "old", "right", "w", "c")
        except MekoError as err:
            return [name for name, _ in log], plan, str(err)
        return [name for name, _ in log], plan, None

    def test_plain_memory_is_edited(self):
        self.assertEqual(self.rewrite(error=None)[0], ["memory_update"])

    def test_promoted_memory_is_replaced_before_the_old_one_goes(self):
        steps, plan, _ = self.rewrite()
        self.assertEqual(steps, ["memory_update", "memory_add", "memory_promote", "delete"])
        self.assertEqual(plan.result["replaced"], {"old": "new"})

    def test_old_memory_stays_if_the_new_one_is_not_promoted(self):
        steps, plan, err = self.rewrite(inserted=False)
        self.assertNotIn("delete", steps)
        self.assertIn("left alone", err)

    def test_other_errors_replace_nothing(self):
        steps, _, err = self.rewrite(error="memory_update: not_found")
        self.assertEqual((steps, err), (["memory_update"], "memory_update: not_found"))


class Setup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_token_failure_says_why(self):
        failed = subprocess.CompletedProcess([], 1, "", "meko: read-only file system\n")
        with mock.patch.dict(meko.os.environ, clear=True), mock.patch.object(meko.shutil, "which", return_value="meko"), \
                mock.patch.object(meko.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(meko.MekoError, "read-only file system.*sandbox"):
                meko._token()

    def test_recall_command_points_at_main(self):
        project = tomllib.loads((Path(__file__).resolve().parent.parent / "pyproject.toml").read_text())
        self.assertEqual(project["project"]["scripts"], {"recall": "recall.cli:main"})
        self.assertTrue(callable(cli.main))

    def test_claude_imports_the_rules_once(self):
        (self.dir / "CLAUDE.md").write_text("# Mine\n")
        for _ in range(2):
            cli.add_rules(self.dir, "pack")
        self.assertEqual((self.dir / "CLAUDE.md").read_text(), "# Mine\n\n@AGENTS.md\n")
        self.assertEqual((self.dir / "AGENTS.md").read_text().count("## Shared memory (Recall)"), 1)

    def test_claude_file_is_made(self):
        cli.add_rules(self.dir, "pack")
        self.assertEqual((self.dir / "CLAUDE.md").read_text(), "@AGENTS.md\n")

    def test_claude_symlink_is_left_alone(self):
        (self.dir / "AGENTS.md").write_text("# Rules\n")
        (self.dir / "CLAUDE.md").symlink_to("AGENTS.md")
        cli.add_rules(self.dir, "pack")
        self.assertNotIn("@AGENTS.md", (self.dir / "AGENTS.md").read_text())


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
