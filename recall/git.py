"""The few git operations Recall needs."""
import io
import subprocess
import tarfile
from dataclasses import dataclass
from datetime import datetime

TRAILER = "Meko-Conversation"


class GitError(RuntimeError):
    pass


@dataclass
class Commit:
    sha: str
    parent: str
    authored: datetime
    subject: str
    conversation: str
    files: list


class Repo:
    def __init__(self, path="."):
        self.path = path
        self.root = self("rev-parse", "--show-toplevel").strip()

    def __call__(self, *args, cwd=None):
        out = subprocess.run(["git", *args], cwd=cwd or self.path, capture_output=True, text=True)
        if out.returncode:
            raise GitError(f"git {args[0]}: {out.stderr.strip()}")
        return out.stdout

    def commits(self, ref="HEAD"):
        """Commits on ref that name the Meko conversation they came from, oldest first."""
        fmt = f"%H%x1f%P%x1f%aI%x1f%s%x1f%(trailers:key={TRAILER},valueonly,separator=%x2C)%x1e"
        found = []
        for row in self("log", "--reverse", f"--format={fmt}", ref).split("\x1e"):
            if not row.strip():
                continue
            sha, parents, when, subject, conv = row.strip("\n").split("\x1f")
            if conv.strip():
                files = self("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", sha).split("\n")
                found.append(Commit(sha, parents.split(" ")[0], datetime.fromisoformat(when), subject,
                                    conv.split(",")[-1].strip().replace("-", ""), [f for f in files if f]))
        return found

    def export(self, ref, dest):
        """Write ref's tree to dest without touching the working copy."""
        out = subprocess.run(["git", "archive", "--format=tar", ref], cwd=self.root, capture_output=True)
        if out.returncode:
            raise GitError(out.stderr.decode())
        with tarfile.open(fileobj=io.BytesIO(out.stdout)) as tar:
            tar.extractall(dest, filter="data")
