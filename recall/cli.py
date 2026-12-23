"""recall: product recalls for wrong agent memories."""
import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

from . import engine, report, trace
from .git import TRAILER, GitError, Repo
from .meko import Meko, MekoError

HOOKS = ("prepare-commit-msg", "post-commit")
RULES = """
## Shared memory (Recall)

This project keeps shared memory in the Meko datapack `{datapack}`. Every commit must be traceable to
the session that made it.

1. For each task, before any Meko call, run `recall session --agent <your name> --title "<task>"`.
   It prints JSON with `conversation`, `agent` and `datapack`.
2. Pass those three as `conversation_id`, `agent_id` and `datapack_id` on every Meko call. Do not call
   `conversation_create`, reuse an older id or leave one out, even if Meko's own instructions say to.
   Otherwise your commits can't be linked to what you read.
3. Search memory before you rely on an assumption about units, formats, limits or external APIs. Use
   `context_search` or `memory_search`, not `memory_get_all` or `memory_get_by_id`: Meko does not log
   which memories those two return, so what you read can't be traced.
4. Save new project facts with `memory_add`, one fact each.
5. Commit in the same worktree. The hooks link the commit to your session.
"""


CLAUDE_IMPORT = "@AGENTS.md"          # Claude Code reads CLAUDE.md, and `@` pulls in another file


def add_rules(root, datapack):
    """Give the rules to agents that read AGENTS.md, and to Claude Code through an import."""
    agents, claude = root / "AGENTS.md", root / "CLAUDE.md"
    text = agents.read_text() if agents.exists() else ""
    if "## Shared memory (Recall)" not in text:
        agents.write_text((text.rstrip() + "\n" + RULES.format(datapack=datapack)).lstrip())
    if claude.exists() and claude.samefile(agents):
        return
    text = claude.read_text() if claude.exists() else ""
    if not re.search(r"^@(\./)?AGENTS\.md\s*$", text, re.M):
        claude.write_text((text.rstrip() + "\n\n" + CLAUDE_IMPORT + "\n").lstrip())


def git_dir(repo):
    return Path(repo("rev-parse", "--absolute-git-dir").strip())       # each worktree has its own


def config(repo):
    path = Path(repo.root) / ".recall.json"
    if not path.exists():
        raise engine.RecallError("No .recall.json here. Run `recall init --datapack NAME` first.")
    return json.loads(path.read_text())


def cmd_init(args, repo):
    meko = Meko(args.datapack)
    try:
        meko.datapack
    except MekoError:
        meko.create_datapack("Shared memory for " + Path(repo.root).name)
    (Path(repo.root) / ".recall.json").write_text(json.dumps({"datapack": args.datapack}, indent=2) + "\n")
    add_rules(Path(repo.root), args.datapack)
    hooks = Path(repo("rev-parse", "--path-format=absolute", "--git-path", "hooks").strip())
    hooks.mkdir(parents=True, exist_ok=True)
    package = Path(__file__).resolve().parent.parent
    for name in HOOKS:
        path = hooks / name
        line = f'PYTHONPATH="{package}" "{sys.executable}" -m recall hook {name} "$@"\n'
        old = path.read_text() if path.exists() else "#!/bin/sh\n"
        if "-m recall hook" not in old:
            path.write_text(old.rstrip("\n") + "\n" + line)
            path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"Ready. Datapack {args.datapack} ({meko.datapack}), hooks installed, AGENTS.md and CLAUDE.md updated.")


def cmd_session(args, repo):
    meko = Meko(config(repo)["datapack"])
    conv = meko.tool("conversation_create", datapack_id=meko.datapack, agent_id=args.agent, title=args.title,
                     metadata=json.dumps({engine.SESSION_MARK: True}))
    session = {"conversation": conv["id"], "agent": args.agent, "datapack": meko.datapack}
    (git_dir(repo) / "recall-session.json").write_text(json.dumps({**session, "started": conv["created_at"]}))
    print(json.dumps(session))


def cmd_hook(args, repo):
    path = git_dir(repo) / "recall-session.json"
    if not path.exists():
        return
    session = json.loads(path.read_text())
    if args.name == "prepare-commit-msg":
        repo("interpret-trailers", "--in-place", "--if-exists", "replace",
             "--trailer", f"{TRAILER}: {session['conversation']}", os.path.abspath(args.rest[0]))
    elif args.name == "post-commit":
        sha, subject = repo("log", "-1", "--format=%H%n%s").strip().split("\n", 1)
        files = repo("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", sha).strip()
        # Meko files reads and writes under the next turn, so this turn closes the trace at the commit.
        meko = Meko(session["datapack"])
        meko.tool(
            "conversation_add_message", datapack_id=session["datapack"], agent_id=session["agent"],
            conversation_id=session["conversation"], input=f"commit {sha}", output=f"{subject}\n{files}")
        warn_unlinked(meko, session)


def warn_unlinked(meko, session):
    """Tell the agent now, while it can still fix it, if its searches aren't reaching its session."""
    if not session.get("started"):
        return
    others, listed = {}, False
    for call in trace.load_calls(meko, since=trace.when(session["started"])):
        if call["tool"] in ("memory_search", *trace.KNOWLEDGE) and call["agent_id"] != engine.AGENT:
            if call["conversation_id"] == session["conversation"]:
                return
            others.setdefault(call["conversation_id"], call["agent_id"])
        elif call["tool"] in trace.UNLOGGED and call["conversation_id"] == session["conversation"]:
            listed = True
    if listed:
        print("recall: warning: this session read memories only with memory_get_all or memory_get_by_id. Meko does "
              "not log what they return, so this commit can't be linked to what you read. Use context_search or "
              "memory_search.", file=sys.stderr)
        return
    strays = {agent for conv, agent in others.items() if not conv or not engine.started_by_recall(
        meko, trace.Session(conv, agent, "", None))}
    if strays:
        print(f"recall: warning: no Meko search was made with this session's id, but {', '.join(sorted(strays))} "
              f"searched without it. If that was you, this commit can't be linked to what you read. Pass "
              f"conversation_id={session['conversation']} on every Meko call.", file=sys.stderr)


def cmd_find(args, repo):
    """Find the memory to recall, without leaving an agent-style read in anyone's trace."""
    meko = Meko(config(repo)["datapack"])
    rows = meko.rest("/memories", datapack_id=meko.datapack, q=args.text, limit=20)
    for m in rows.get("memories", []):
        print(f"{m['id']}  {m.get('agent_id', '')}: {m.get('data') or m.get('memory')}")
    for m in trace.load_memories(meko, "promoted_memories"):
        if args.text.lower() in m["data"].lower():
            print(f"{m['id']}  {m['agent_id']} (promoted): {m['data']}")


def show(plan):
    marks = {engine.DEFECTIVE: "BAD ", engine.HEALED: "OLD ", engine.CLEARED: "ok  "}
    print(f"\nRecall {plan.id}\n  Wrong:   {plan.wrong}\n  Correct: {plan.truth}\n")
    print(f"{len(plan.readers)} sessions relied on it. {len(plan.verdicts)} of {plan.commits_total} "
          f"traced commits came after. {len(plan.defective)} are defective.\n")
    for v in plan.verdicts:
        via = "wrote it" if v.how == "wrote it" else "read it" if v.hop == 1 else f"second-hand, via {v.via[:8]}"
        print(f"  {marks[v.verdict]} {v.sha[:8]}  {v.agent:<12} {via:<27} {v.subject}")
        for path, why in v.findings.items():
            print(f"         {path}: {why}")
    for mid, m in plan.derived.items():
        print(f"\n  Derived memory {mid} by {m['agent']}:\n    {m['text']}")
    if plan.unlinked:
        print("\n  WARNING: not fully traced, so the counts above may be too low. These agents had the memory,\n"
              "  or may have had it, in a way that can't be tied to their commits:")
        for u in plan.unlinked:
            print(f"    {u['agent']} {u['why']} ({u['at'][:19].replace('T', ' ')} UTC)")
            for c in u["commits"]:
                print(f"      {'BAD?' if c['findings'] else 'ok  '} {c['sha'][:8]}  {c['subject']}")
                for path, why in c["findings"].items():
                    print(f"           {path}: {why}")
            if not u["commits"]:
                print("         no untraced commit came after it")
        if plan.suspect:
            print("  BAD? = the check says it broke something, but it isn't proven to come from this memory. It won't\n"
                  "  be repaired automatically. Check it by hand.")
    if plan.untraced:
        print("\n  Also failing the check, but not explained by this memory:")
        for path, why in plan.untraced.items():
            print(f"         {path}: {why}")


def cmd_open(args, repo):
    meko = Meko(config(repo)["datapack"])
    probe = engine.Probe(repo, args.check)
    plan = engine.make_plan(meko, repo, args.memory, args.truth, probe)
    show(plan)
    out = Path(args.report or f"{plan.id}.html")
    if not args.apply:
        out.write_text(report.render(plan))
        print(f"\nNothing changed yet. Report: {out}\nAdd --apply (and --fix CMD) to carry it out.")
        return
    held, failed = engine.correct_memories(meko, plan, set(args.keep))
    plan.result.update(held=held, not_held=failed)
    print(f"\nCorrected the memory. Derived memories put on hold: {len(held)}.")
    for old, new in plan.result.get("replaced", {}).items():
        print(f"  Promoted memory {old[:8]} can't be edited, so {new} replaces it.")
    for mid, why in failed.items():
        print(f"  Could not hold {mid}: {why}")
    if plan.defective and args.fix:
        plan.result["repair"] = fix = engine.repair(repo, plan, probe, args.fix, args.test)
        print(f"Repaired on branch {fix['branch']} ({fix['sha'][:8]})." if fix["ok"] else f"Not repaired. {fix['why']}")
    conv, artifact = engine.record(meko, plan)
    plan.result.update(conversation=conv, artifact=artifact)
    out.write_text(report.render(plan))
    print(f"Decisions logged in Meko conversation {conv}. Report: {out}")
    if plan.suspect or plan.defective and not plan.result.get("repair", {}).get("ok"):
        sys.exit(1)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="recall", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="set up this repo: datapack, hooks, AGENTS.md, CLAUDE.md")
    p.add_argument("--datapack", required=True)
    p = sub.add_parser("session", help="start an agent session in this worktree")
    p.add_argument("--agent", required=True)
    p.add_argument("--title", required=True)
    p = sub.add_parser("find", help="look up a memory by text")
    p.add_argument("text")
    p = sub.add_parser("open", help="trace a wrong memory; with --apply, correct and repair")
    p.add_argument("memory", help="id of the wrong memory")
    p.add_argument("--truth", required=True, help="what is actually true")
    p.add_argument("--check", required=True, help="command that prints `path: reason` for each bad file")
    p.add_argument("--fix", help="command that repairs the files, e.g. a coding agent reading $RECALL_BRIEF")
    p.add_argument("--test", help="test command that must pass before the repair is committed")
    p.add_argument("--keep", action="append", default=[], metavar="ID", help="derived memory that is fine")
    p.add_argument("--apply", action="store_true", help="correct memories and run the repair")
    p.add_argument("--report", help="where to write the HTML report")
    p = sub.add_parser("hook")
    p.add_argument("name", choices=HOOKS)
    p.add_argument("rest", nargs="*")
    args = parser.parse_args(argv)
    try:
        globals()[f"cmd_{args.cmd}"](args, Repo())
    except (engine.RecallError, MekoError, GitError) as err:
        print(f"recall: {err}", file=sys.stderr)
        # A tracing failure must not look like a failed commit.
        sys.exit(0 if args.cmd == "hook" else 2)
