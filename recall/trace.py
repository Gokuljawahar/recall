"""Who read a memory, what they wrote afterwards, and who read that."""
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta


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
            return sessions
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
        # The turn logged by the post-commit hook is exact. A rebase changes the sha, so fall back
        # to the author date, which git keeps to the second.
        made = exposure.session.commits.get(commit.sha) or commit.authored + timedelta(seconds=1)
        if made >= exposure.at:
            hits.append((commit, exposure))
    return hits
