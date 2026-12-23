"""Stands in for a coding agent so the demo runs offline. Use a real one with --fix (see README)."""
import os

EDITS = {
    "billing/invoice.py": ("txn['amount']:,.2f", "txn['amount'] / 100:,.2f"),
    "billing/refunds.py": ('txn["amount"] > LIMIT_INR', 'txn["amount"] / 100 > LIMIT_INR'),
    "billing/ledger.py": ('"amount_inr": txn["amount"]', '"amount_inr": txn["amount"] / 100'),
}
for path in os.environ["RECALL_FILES"].split("\n"):
    old, new = EDITS[path]
    text = open(path).read()
    assert old in text, path
    open(path, "w").write(text.replace(old, new))
