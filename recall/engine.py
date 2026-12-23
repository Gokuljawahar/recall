"""Plan a recall, then carry it out."""
import base64
import json
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from . import trace as tracing
from .meko import MekoError

AGENT = "recall"
NO_CONVERSATION = "0" * 32
SESSION_MARK = "recall_session"       # in the metadata of conversations that `recall session` made
DEFECTIVE, HEALED, CLEARED = "defective", "already fixed", "cleared"


class RecallError(RuntimeError):
    pass


@dataclass
class Verdict:
    sha: str
    subject: str
    agent: str
    session: str
    title: str
    hop: int
    via: str          # memory id that exposed the session
    how: str          # the Meko call that returned it, or "wrote it"
    read_at: str
    verdict: str
    findings: dict    # file -> what the probe said
    files: list


@dataclass
class Plan:
    id: str
    memory_id: str
    wrong: str
    truth: str
    writer: str
    writer_session: str
    opened_at: str
    verdicts: list = field(default_factory=list)
    derived: dict = field(default_factory=dict)
    readers: list = field(default_factory=list)      # every exposed session, with or without commits
    untraced: dict = field(default_factory=dict)     # defects at HEAD this recall can't explain
    unlinked: list = field(default_factory=list)     # sessions whose commits can't be known, and the suspects
    commits_total: int = 0
    result: dict = field(default_factory=dict)

    @property
    def defective(self):
        return [v for v in self.verdicts if v.verdict == DEFECTIVE]

    @property
    def suspect(self):
        """Commits that broke something and may have come from this memory, but aren't proven to."""
        return {c["sha"] for u in self.unlinked for c in u["commits"] if c.get("findings")}

    def to_json(self):
        return json.dumps(asdict(self), indent=2, ensure_ascii=False)


class Probe:
    """Runs the user's check against any commit.

    Contract: runs in a checkout of that commit, prints `path: reason` per bad file, and exits 0
    when clean or 1 when it found something. Any other exit code stops the recall, because a
    broken check must never be read as "nothing wrong".
    """

    def __init__(self, repo, command):
        self.repo, self.command, self.cache = repo, command, {}

    def at(self, ref):
        if not ref:
            return {}
        sha = self.repo("rev-parse", ref).strip()
        if sha not in self.cache:
            with tempfile.TemporaryDirectory(prefix="recall-") as tree:
                self.repo.export(sha, tree)
                self.cache[sha] = self.run(tree)
        return self.cache[sha]

    def run(self, tree):
        out = subprocess.run(self.command, shell=True, cwd=tree, capture_output=True, text=True, timeout=600)
        if out.returncode not in (0, 1):
            raise RecallError(f"The check failed to run (exit {out.returncode}): {out.stderr.strip()[-400:]}")
        found = {}
        for line in out.stdout.splitlines():
            path, sep, reason = line.partition(":")
            if sep:
                found[path.strip()] = reason.strip()
        if out.returncode == 1 and not found:
            raise RecallError("The check exited 1 but named no files. It must print `path: reason`. "
                              + out.stderr.strip()[-400:])
        return found if out.returncode == 1 else {}


def get_memory(meko, memory_id):
    try:
        memory = meko.tool("memory_get_by_id", datapack_id=meko.datapack, agent_id=AGENT,
                           conversation_id=NO_CONVERSATION, memory_id=memory_id)
        return memory.get("result", memory)
    except MekoError:
        for row in tracing.load_memories(meko, "promoted_memories"):       # Meko hides these from the tool
            if row["id"] == memory_id:
                return {"memory": row["data"], "agent_id": row["agent_id"], "run_id": row["conversation_id"]}
        raise


def started_by_recall(meko, session):
    """True if `recall session` made this conversation, so its commits carry its id."""
    try:
        found = meko.tool("conversation_get", datapack_id=meko.datapack, agent_id=session.agent,
                          conversation_id=session.id)
    except MekoError:
        return False
    return bool((found.get("metadata") or {}).get(SESSION_MARK))


def make_plan(meko, repo, memory_id, truth, probe):
    memory = get_memory(meko, memory_id)
    wrong = memory["memory"]
    if "(Corrected by recall " in wrong:
        raise RecallError("This memory has already been recalled.")
    now = datetime.now(timezone.utc)
    plan = Plan(f"R-{memory_id[:8]}", memory_id, wrong, truth, memory["agent_id"], memory["run_id"],
                now.isoformat(timespec="seconds"))

    sessions = tracing.load_sessions(meko)
    exposed, plan.derived = tracing.trace(memory_id, sessions)
    exposed = {k: e for k, e in exposed.items() if e.session.agent != AGENT}
    plan.readers = [{"session": e.session.id, "agent": e.session.agent, "title": e.session.title,
                     "hop": e.hop, "via": e.memory, "how": e.tool, "read_at": e.at.isoformat(timespec="seconds")}
                    for e in sorted(exposed.values(), key=lambda e: e.at)]
    commits = repo.commits()
    plan.commits_total = len(commits)
    at_head = probe.at("HEAD")
    explained = set()

    def broke(commit):
        """What this commit introduced, and what of that is still wrong."""
        before, after = probe.at(commit.parent), probe.at(commit.sha)
        introduced = {f: why for f, why in after.items() if f not in before and f in commit.files}
        live = {f: why for f, why in introduced.items() if f in at_head}
        explained.update(live)
        return introduced, live

    plan.unlinked = [{"session": e.session.id, "agent": e.session.agent, "why": why,
                      "at": e.at.isoformat(timespec="seconds"),
                      "commits": [{"sha": c.sha, "subject": c.subject, "findings": broke(c)[1]} for c in maybe]}
                     for e, why, maybe in tracing.unlinked(memory_id, exposed, plan.derived, commits,
                                                           [s for s in sessions if s.agent != AGENT],
                                                           lambda s: started_by_recall(meko, s))]

    for commit, exposure in tracing.exposed_commits(exposed, commits):
        introduced, live = broke(commit)
        verdict = DEFECTIVE if live else HEALED if introduced else CLEARED
        plan.verdicts.append(Verdict(
            commit.sha, commit.subject, exposure.session.agent, exposure.session.id, exposure.session.title,
            exposure.hop, exposure.memory, exposure.tool, exposure.at.isoformat(timespec="seconds"), verdict,
            live or introduced, commit.files))
    plan.untraced = {f: why for f, why in at_head.items() if f not in explained}
    return plan


# carrying it out ---------------------------------------------------------

def rewrite(meko, plan, memory_id, text, agent, conversation):
    """Change a memory's text. Meko refuses to edit a promoted one, so that is replaced: the new text is
    saved and promoted first, and only then is the old one deleted. The recall record keeps the old text."""
    try:
        meko.tool("memory_update", datapack_id=meko.datapack, agent_id=agent, conversation_id=conversation,
                  memory_id=memory_id, text=text)
        return
    except MekoError as err:
        if "memory_is_promoted" not in str(err):
            raise
    ours = {"datapack_id": meko.datapack, "agent_id": AGENT, "conversation_id": NO_CONVERSATION}
    new = meko.tool("memory_add", messages=[{"role": "user", "content": text}], **ours)["results"][0]["id"]
    done = meko.tool("memory_promote", memory_ids=[new], **ours)
    if new not in done["inserted_ids"] + done["updated_ids"]:
        raise MekoError(f"memory_promote: {new} holds the new text but was not promoted, so {memory_id} was left alone")
    meko.delete_promoted(memory_id)
    plan.result.setdefault("replaced", {})[memory_id] = new


def correct_memories(meko, plan, keep=()):
    """Fix the source first, so no agent picks the mistake up while the code is being repaired."""
    rewrite(meko, plan, plan.memory_id, f"{plan.truth} (Corrected by recall {plan.id}.)", plan.writer, plan.writer_session)
    held, failed = [], {}
    for mid, memory in plan.derived.items():
        if mid in keep:
            continue
        try:
            rewrite(meko, plan, mid, f"ON HOLD, do not rely on this until a person has checked it (recall {plan.id}): "
                                     f"{memory['text']}", memory["agent"], memory["session"])
            held.append(mid)
        except MekoError as err:
            failed[mid] = str(err)
    return held, failed


def brief(plan):
    lines = [f"Recall {plan.id}: a shared project memory was wrong, and code was written from it.", "",
             f"Wrong: {plan.wrong}", f"Correct: {plan.truth}", "",
             "Fix only these files, and change only what the wrong belief caused. Do not commit.", ""]
    for v in plan.defective:
        for path, why in v.findings.items():
            lines.append(f"- {path}: {why} (commit {v.sha[:8]} by {v.agent}: {v.subject})")
    return "\n".join(lines) + "\n"


def repair(repo, plan, probe, fix_command, test_command=None):
    """Run the fixer on a branch of its own. Commit only if the check and the tests agree."""
    files = sorted({f for v in plan.defective for f in v.findings})
    branch = f"recall/{plan.id}"
    with tempfile.TemporaryDirectory(prefix="recall-fix-") as tmp:
        tree, note = os.path.join(tmp, "tree"), os.path.join(tmp, "brief.md")
        with open(note, "w") as f:
            f.write(brief(plan))
        repo("worktree", "add", "-q", "-b", branch, tree, "HEAD")
        committed = False
        try:
            env = {**os.environ, "RECALL_BRIEF": note, "RECALL_FILES": "\n".join(files), "RECALL_TRUTH": plan.truth,
                   "RECALL_WRONG": plan.wrong}
            run = subprocess.run(fix_command, shell=True, cwd=tree, env=env, capture_output=True, text=True, timeout=1800)
            if run.returncode:
                return {"ok": False, "why": f"The fixer failed: {run.stderr.strip()[-400:]}"}
            repo("add", "-A", cwd=tree)
            changed = [f for f in repo("diff", "--cached", "--name-only", cwd=tree).split("\n") if f]
            if not changed:
                return {"ok": False, "why": "The fixer changed nothing."}
            strays = sorted(set(changed) - set(files))
            if strays:
                return {"ok": False, "why": f"The fixer touched files outside the recall: {', '.join(strays)}"}
            left = [f for f in probe.run(tree) if f in files]
            if left:
                return {"ok": False, "why": f"Still wrong after the fix: {', '.join(left)}"}
            if test_command:
                tests = subprocess.run(test_command, shell=True, cwd=tree, capture_output=True, text=True, timeout=1800)
                if tests.returncode:
                    return {"ok": False, "why": f"Tests fail after the fix: {(tests.stdout + tests.stderr).strip()[-400:]}"}
            message = (f"Recall {plan.id}: repair code written from a wrong memory\n\n"
                       f"Wrong: {plan.wrong}\nCorrect: {plan.truth}\n\n"
                       + "".join(f"Repairs: {v.sha}\n" for v in plan.defective) + f"Recalled-Memory: {plan.memory_id}\n")
            repo("-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", message, cwd=tree)
            committed = True
            return {"ok": True, "branch": branch, "files": changed, "tested": bool(test_command),
                    "sha": repo("rev-parse", "HEAD", cwd=tree).strip(),
                    "diff": repo("show", "--format=", "HEAD", cwd=tree)}
        finally:
            repo("worktree", "remove", "--force", tree)
            if not committed:
                repo("branch", "-D", branch)


def record(meko, plan):
    """Leave Recall's own decisions in Meko: one turn per verdict, and the notice as an artifact."""
    pack = meko.datapack
    conv = meko.tool("conversation_create", datapack_id=pack, agent_id=AGENT,
                     title=f"Recall {plan.id}", session_id=f"{plan.id}-{plan.opened_at}")["id"]
    for v in plan.verdicts:
        read = "the recalled memory" if v.hop == 1 else f"memory {v.via[:8]}, derived from it ({v.hop - 1} step away)"
        why = "; ".join(f"{f}: {r}" for f, r in v.findings.items()) or "the check found nothing this commit broke"
        meko.tool("conversation_add_message", datapack_id=pack, agent_id=AGENT, conversation_id=conv,
                  input=f"Was {v.sha[:8]} ({v.subject}) affected?", output=v.verdict,
                  reasoning=f"{v.agent} {'wrote' if v.how == 'wrote it' else 'read'} {read} at {v.read_at}, before this commit. Result: {why}.")
    notice = meko.tool("artifact_put", datapack_id=pack, agent_id=AGENT, conversation_id=conv,
                       filename=f"{plan.id}.json", content_type="application/json",
                       content_base64=base64.b64encode(plan.to_json().encode()).decode())
    return conv, notice["artifact_id"]
