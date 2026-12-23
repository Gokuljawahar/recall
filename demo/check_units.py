"""The check for the demo recall: run each module on a known payment and see if the rupees are right.

PayGate says 125000 for a payment of Rs 1,250.00. Prints `path: reason`, exits 1 if anything is wrong.
"""
import os
import sys

sys.path.insert(0, os.getcwd())
sys.dont_write_bytecode = True
TXN = {"id": "txn_1", "amount": 125000, "email": "a@example.com"}


def invoice():
    from billing.invoice import total_line
    got = total_line(TXN)
    return None if got == "Total: Rs 1,250.00" else f"a Rs 1,250.00 payment prints as '{got}'"


def refunds():
    from billing.refunds import needs_approval
    return "a Rs 1,250 refund is sent for manual approval (limit is Rs 5,000)" if needs_approval(TXN) else None


def ledger():
    from billing.ledger import row
    got = row(TXN)["amount_inr"]
    return None if got == 1250 else f"a Rs 1,250 payment is booked as Rs {got:,}"


bad = False
for path, check in {"billing/invoice.py": invoice, "billing/refunds.py": refunds, "billing/ledger.py": ledger}.items():
    if os.path.exists(path):
        reason = check()
        if reason:
            bad = True
            print(f"{path}: {reason}")
sys.exit(bad)
