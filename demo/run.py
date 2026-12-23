"""Seed a repo with scripted agents working through a real Meko, then recall the wrong memory.

    python demo/run.py [folder] [--seed-only]

The agents are scripted: what each one types is fixed. The Meko calls, traces, commits, check and repair
are real, and each agent only writes the wrong code if its own search returned the wrong belief.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from recall.meko import Meko  # noqa: E402

WRONG = "PayGate returns every transaction amount in rupees, so no conversion is needed."
TRUTH = "PayGate returns every transaction amount in paise. Divide by 100 to get rupees."
args = [a for a in sys.argv[1:] if not a.startswith("--")]
repo = Path(args[0] if args else tempfile.mkdtemp(prefix="recall-demo-")).resolve()
repo.mkdir(parents=True, exist_ok=True)
pack = "billing-" + uuid.uuid4().hex[:6]
env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
quiet = {"check": True, "cwd": repo, "env": env}


def git(*a):
    subprocess.run(["git", *a], **quiet)


def recall(*a, check=True):
    return subprocess.run([sys.executable, "-m", "recall", *a], cwd=repo, env=env, check=check,
                          capture_output=a[0] == "session", text=True)


class Agent:
    def __init__(self, name, task):
        self.name = name
        out = json.loads(recall("session", "--agent", name, "--title", task).stdout)
        self.meko = Meko(out["datapack"])
        self.ids = {"datapack_id": out["datapack"], "agent_id": name, "conversation_id": out["conversation"]}
        print(f"  {name}: {task}")

    def search(self, query, limit=1):
        found = self.meko.tool("memory_search", query=query, limit=limit, **self.ids)["results"]
        for m in found:
            print(f"      read  {m['id'][:8]}  {m['memory']}")
        return [m["memory"] for m in found]

    def remember(self, text):
        saved = self.meko.tool("memory_add", messages=[{"role": "user", "content": text}], **self.ids)["results"][0]
        print(f"      saved {saved['id'][:8]}  {text}")
        return saved["id"]

    def commit(self, path, text, message):
        (repo / path).parent.mkdir(exist_ok=True)
        (repo / path).write_text(text)
        git("add", path)
        git("commit", "-q", "-m", message)
        print(f"      committed: {message}")
        time.sleep(1.1)      # git keeps times to the second


git("init", "-q", "-b", "main")
git("config", "user.name", "Demo")
git("config", "user.email", "demo@example.com")
recall("init", "--datapack", pack)
(repo / ".gitignore").write_text("__pycache__/\nR-*.html\n")
git("add", "-A")
git("commit", "-q", "-m", "Set up the project")

print("\nAgents at work")
a = Agent("claude-code", "Connect to PayGate")
memory = a.remember(WRONG)
a.commit("billing/paygate.py", '"""PayGate client (canned reply)."""\n\n\ndef fetch(txn_id):\n'
         '    return {"id": txn_id, "amount": 125000, "email": "a@example.com"}\n', "Add PayGate client")

a = Agent("cursor", "Print invoice totals")
rupees = any("in rupees" in m for m in a.search("What unit are PayGate transaction amounts in?"))
a.commit("billing/invoice.py", "def total_line(txn):\n    return f\"Total: Rs {txn['amount']"
         + ("" if rupees else " / 100") + ":,.2f}\"\n", "Add invoice total line")

a = Agent("codex", "Hold large refunds for approval")
rupees = any("in rupees" in m for m in a.search("PayGate transaction amount unit for the refund limit"))
a.remember("Ledger rows can copy the gateway amount straight into the amount_inr column.")
a.commit("billing/refunds.py", 'LIMIT_INR = 5000\n\n\ndef needs_approval(txn):\n    return txn["amount"]'
         + ("" if rupees else " / 100") + " > LIMIT_INR\n", "Require approval for refunds over Rs 5,000")

a = Agent("cursor", "Log each PayGate transaction")
a.search("What does a PayGate transaction amount look like?")
a.commit("billing/audit.py", 'def entry(txn):\n    return f"paygate {txn[\'id\']}"\n', "Log transaction ids")

a = Agent("kiro", "Write ledger rows")
copy = any("straight into" in m for m in a.search("How do I fill the amount_inr column in ledger rows?"))
a.commit("billing/ledger.py", 'def row(txn):\n    return {"id": txn["id"], "amount_inr": txn["amount"]'
         + ("" if copy else " / 100") + "}\n", "Write ledger rows")

a = Agent("codex", "Email receipts")
a.commit("billing/receipt.py", 'def recipient(txn):\n    return txn["email"].lower()\n', "Send receipts to the payer")

check = f'"{sys.executable}" "{ROOT}/demo/check_units.py"'
print(f"\nRepo: {repo}\nWrong memory: {memory}")
if "--seed-only" in sys.argv:
    print(f"Check: {check}")
else:
    done = recall("open", memory, "--truth", TRUTH, "--check", check, "--apply",
                  "--fix", f'"{sys.executable}" "{ROOT}/demo/scripted_fixer.py"', check=False)
    print("\nA new agent asks the same question")
    Agent("claude-code", "New task").search("What unit are PayGate transaction amounts in?")
    sys.exit(done.returncode)
