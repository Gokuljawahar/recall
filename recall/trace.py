"""Who read a memory, what they wrote afterwards, and who read that."""
import json
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .meko import MekoError

LISTED = 20                                        # how many memories memory_get_all returns, newest first
UNLOGGED = ("memory_get_all", "memory_get_by_id")  # Meko logs these calls, but not which memories they returned
KNOWLEDGE = ("context_search", "knowledgebase_search")   # for shared knowledge it logs only how many


def when(text):
    """Meko's timestamps carry nanoseconds, which datetime can't parse."""
    text = text.replace("Z", "+00:00")
    head, dot, rest = text.partition(".")
    if dot:
        digits = rest[:len(rest) - 6]
        text = f"{head}.{digits[:6]:0<6}{rest[-6:]}"
    return datetime.fromisoformat(text)


@dataclass
class Session:
    id: str
    agent: str
    title: str
    started: datetime
    reads: list = field(default_factory=list)     # (time, memory id, tool)
    wrote: list = field(default_factory=list)     # (turn time, memory id, text)
    commits: dict = field(default_factory=dict)   # sha -> turn time
    listed: list = field(default_factory=list)    # (time, memory ids it may have returned, tool), when not logged
    known: bool = True                            # False when Meko has no conversation with this id


@dataclass
class Exposure:
    session: Session
    memory: str       # the memory this session read
    at: datetime
    tool: str
    hop: int          # 1 read the recalled memory itself, 2+ read something derived from it


def load_sessions(meko):
    sessions, offset = [], 0
    while True:
        page = meko.rest(f"/datapacks/{meko.datapack}/conversations", limit=200, offset=offset)
        for row in page["conversations"]:
            sessions.append(load_session(meko, row))
        if not page["has_more"]:
            return add_unfiled(meko, sessions)
        offset += len(page["conversations"])


def load_session(meko, row):
    session, offset = Session(row["id"], row["agent_id"], row.get("title") or "", when(row["started_at"])), 0
    while True:
        conv = meko.rest(f"/datapacks/{meko.datapack}/conversations/{row['id']}",
                         messages_limit=500, messages_offset=offset)["conversation"]
        for turn in conv["thread"]:
            at = when(turn["started_at"])
            for call in turn.get("calls") or []:
                for step in call.get("steps") or []:
                    for mid in step.get("ids") or []:
                        session.reads.append((when(call["at"]), mid, call["tool"]))
            ids = (turn.get("memory_ids") or []) + (turn.get("promoted_memory_ids") or [])
            texts = (turn.get("memory_texts") or []) + (turn.get("promoted_memory_texts") or [])
            session.wrote += [(at, mid, text) for mid, text in zip(ids, texts)]
            if (turn.get("input") or "").startswith("commit "):
                session.commits[turn["input"].split()[1]] = at
        if not conv.get("thread_has_more"):
            return session
        offset += len(conv["thread"])


def load_calls(meko, since=None):
    """The datapack's call log, newest first. It has every call, whatever conversation_id it was sent with."""
    query = {"datapack": meko.datapack, "limit": 200}
    while True:
        page = meko.rest("/calls", **query)
        for call in page["calls"]:
            if since and when(call["at"]) < since:
                return
            yield call
        if not page["more"] or not page["calls"]:
            return
        query["before"] = page["calls"][-1]["id"]


def load_memories(meko, kind="memories"):
    """kind is "memories", or "promoted_memories" for the ones promoted to shared knowledge."""
    number = 1
    while True:
        page = meko.rest("/" + kind.replace("_", "-"), datapack_id=meko.datapack, page=number, page_size=100)
        yield from page[kind]
        if number >= page["total_pages"]:
            return
        number += 1


def kept_ids(meko, call):
    """The memories a call returned, from its kept contents. None if Meko didn't keep them (off by default)."""
    if not call.get("has_contents"):
        return None
    try:
        reply = json.loads(meko.rest(f"/calls/{call['id']}")["reply"])
        if call["tool"] in KNOWLEDGE:
            rows = reply["results"] if call["tool"] == "knowledgebase_search" else reply["results"]["knowledge_base"]
            ids = [(row.get("metadata_filters") or {}).get("memory_id") for row in rows or []]
        elif call["tool"] == "memory_get_all":
            ids = [row["id"] for row in (reply.get("memories") or []) + (reply.get("promoted_memories") or [])]
        else:
            ids = [(reply.get("result") or reply)["id"]]
    except (MekoError, ValueError, KeyError, TypeError, AttributeError):       # expired, or cut short
        return None
    return [mid for mid in ids if mid]


def add_unfiled(meko, sessions):
    """Add the reads and memories that no recorded turn holds.

    A thread lacks whatever came after its last turn, and whatever was sent without its id. Calls sent
    under an id Meko has no conversation for become a session of their own, so the trace can still pass
    through them, and `unlinked` can say that their commits are not known.
    """
    by_id = {s.id: s for s in sessions}

    def owner(conversation, agent, at):
        key = conversation or f"no id, {agent}"
        if key not in by_id:
            by_id[key] = Session(key, agent, "", at, known=False)
            sessions.append(by_id[key])
        session = by_id[key]
        if not session.known:
            session.started = min(session.started, at)
        return session

    memories = [(when(m["created_at"]), None, m) for m in load_memories(meko)]
    memories += [(when(m["created_at"]), when(m.get("promoted_to_kb_at") or m["created_at"]), m)
                 for m in load_memories(meko, "promoted_memories")]
    memories.sort(key=lambda row: row[0])

    def possible(tool, at):
        """What a call at this time could have returned, when Meko only says that it returned something."""
        private = [m["id"] for made, promoted, m in memories if made <= at and not (promoted and promoted <= at)]
        shared = [m["id"] for _, promoted, m in memories if promoted and promoted <= at]
        if tool in KNOWLEDGE:
            return frozenset(shared)
        return frozenset(private[-LISTED:] + shared[-LISTED:] if tool == "memory_get_all" else private)

    for call in load_calls(meko):
        at, tool = when(call["at"]), call["tool"]
        ids = [mid for step in call.get("steps") or [] for mid in step.get("ids") or []]
        if call.get("ok", True) and (tool in UNLOGGED or tool in KNOWLEDGE and call.get("kb_n")):
            seen = kept_ids(meko, call)
            maybe = possible(tool, at) if seen is None else ()
            ids += seen or []
            if maybe:
                owner(call["conversation_id"], call["agent_id"], at).listed.append((at, maybe, tool))
        if ids:
            session = owner(call["conversation_id"], call["agent_id"], at)
            have = set(session.reads)
            session.reads += [r for r in ((at, mid, tool) for mid in ids) if r not in have]
    filed = {mid for s in sessions for _, mid, _ in s.wrote}
    for at, _, memory in memories:
        if memory["id"] not in filed:
            owner(memory["conversation_id"], memory["agent_id"], at).wrote.append((at, memory["id"], memory["data"]))
    return sessions


def trace(memory_id, sessions):
    """Walk outwards from one memory. Returns ({session id: Exposure}, {derived memory id: ...}).

    The session that wrote the memory is exposed from its start: it held the belief before saving it.
    Any other is exposed from its first read. What a session saved after that may carry the mistake,
    so readers of those memories are exposed too, one hop further out.
    """
    exposed, derived = {}, {}
    queue, seen = deque([(memory_id, 0)]), {memory_id}
    while queue:
        mid, hop = queue.popleft()
        for session in sessions:
            hits = [(at, tool) for at, read_id, tool in session.reads if read_id == mid]
            if hop == 0 and any(new_id == mid for _, new_id, _ in session.wrote):
                hits.append((session.started, "wrote it"))
            if not hits:
                continue
            at, tool = min(hits)
            known = exposed.get(session.id)
            if known and known.at <= at:
                continue        # an earlier exposure already covers everything after this one
            exposed[session.id] = Exposure(session, mid, at, tool, hop + 1)
            for wrote_at, new_id, text in session.wrote:
                if wrote_at >= at and new_id not in seen:
                    seen.add(new_id)
                    derived[new_id] = {"text": text, "agent": session.agent, "session": session.id, "hop": hop + 1}
                    queue.append((new_id, hop + 1))
    return exposed, derived


def exposed_commits(exposed, commits):
    """Commits whose session had already read the memory when they were made."""
    hits = []
    for commit in commits:
        exposure = exposed.get(commit.conversation)
        if not exposure:
            continue
        if made(commit, exposure.session) >= exposure.at:
            hits.append((commit, exposure))
    return hits


def made(commit, session=None):
    """When a commit was made. The turn logged by the post-commit hook is exact. A rebase changes the
    sha, so fall back to the author date, which git keeps to the second."""
    return (session and session.commits.get(commit.sha)) or commit.authored + timedelta(seconds=1)


def unlinked(memory_id, exposed, derived, commits, sessions, started_by_recall):
    """Reads that can't be tied to commits: sent under the wrong conversation_id, or made with a call
    whose results Meko does not log.

    Returns [(Exposure, reason, [commits that may be affected but were not traced])]. An agent that
    reads in one conversation and commits in another looks harmless on both sides, so say so.
    """
    by_id = {s.id: s for s in sessions}
    traced = {c.sha for c, _ in exposed_commits(exposed, commits)}
    others = [(c, by_id.get(c.conversation)) for c in commits if c.sha not in traced]
    committed = {c.conversation for c in commits}
    committers = {by_id[c].agent for c in committed if c in by_id}

    def suspects(session, at):
        # An agent that never committed under this name may have committed under another.
        return [c for c, s in others if made(c, s) >= at and
                (session.agent not in committers or not s or s.agent == session.agent)]

    found = []
    for exposure in sorted(exposed.values(), key=lambda e: e.at):
        mine = exposure.session
        if mine.known and (mine.id in committed or started_by_recall(mine)):
            # A real Recall session, but perhaps an old one: was a newer one open when it read this?
            reads = [at for at, mid, _ in mine.reads if mid == memory_id or mid in derived]
            maybe = [c for c, s in others if s and s.agent == mine.agent and s.id != mine.id
                     and any(mine.started < s.started <= at <= made(c, s) for at in reads)]
            if maybe:
                found.append((exposure, "used the conversation_id of an earlier session", maybe))
            continue
        reason = "used a conversation that `recall session` did not start" if mine.known else \
                 "gave no conversation_id" if mine.id.startswith("no id, ") else \
                 "gave a conversation_id that Meko does not know"
        found.append((exposure, reason, suspects(mine, exposure.at)))

    for mine in sessions:
        hits = [(at, tool) for at, ids, tool in mine.listed if memory_id in ids or not ids.isdisjoint(derived)]
        if not hits:
            continue
        at, tool = min(hits)
        if mine.id in exposed and exposed[mine.id].at <= at:
            continue        # a search had already returned it, so everything after is traced
        ours = mine.id in committed or mine.known and started_by_recall(mine)
        maybe = [c for c, s in others if s is mine and made(c, s) >= at] if ours else suspects(mine, at)
        saved = sum(wrote_at >= at for wrote_at, _, _ in mine.wrote)
        if maybe or saved or not ours:
            what = "shared knowledge" if tool in KNOWLEDGE else "memories"
            reason = f"called {tool}, and Meko did not log which {what} it returned, so it may have seen this one"
            if saved:
                reason += f". It saved {saved} {'memory' if saved == 1 else 'memories'} afterwards"
            found.append((Exposure(mine, memory_id, at, tool, 0), reason, maybe))
    return found
