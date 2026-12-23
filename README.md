# Recall

**Product recalls for wrong agent memories.**

When coding agents share a memory, they share its mistakes. One agent saves "PayGate amounts are in rupees",
three others build on it, and every test they wrote agrees with them. Correcting the memory stops the next
mistake. It does nothing about the code already merged.

Recall starts from the wrong memory and works forwards:

1. **Trace.** Reads Meko's decision traces to find every session that was given the memory, and every session
   that read something *written by* those sessions.
2. **Prove.** Runs your check on each exposed commit and on its parent. A commit is defective only if it
   introduced the fault and the fault is still there. Being exposed is not enough.
3. **Correct.** Fixes the memory in Meko and puts memories derived from it on hold, before touching code.
4. **Repair.** Has an agent fix the defective files on a separate branch. The branch is kept only if the check
   and your tests pass and no other file was touched. A person reviews and merges it.

## Try it

Needs Python 3.12+, Git and [Meko](https://github.com/yugabyte/meko) running on this computer (macOS or Linux;
on Windows use WSL2). No Python packages to install.

```sh
curl -fsSL https://mekodata.ai/install.sh | sh
meko start
python3 demo/run.py /tmp/recall-demo
```

The demo's agents and fixer are **scripted** so it runs offline. Everything else is real: Meko memories,
searches and traces, commits, the check, the repair branch.

## Use it on a project

```sh
python3 -m venv ~/.local/share/recall-venv               # install the `recall` command once
~/.local/share/recall-venv/bin/pip install -e /path/to/recall
ln -s ~/.local/share/recall-venv/bin/recall ~/.local/bin/recall

recall init --datapack my-project                        # hooks, datapack, rules in AGENTS.md and CLAUDE.md
recall session --agent cursor --title "Invoice totals"
recall find "rupees"                                     # get the memory id
recall open MEMORY_ID --truth "PayGate returns paise." --check ./check.sh
```

`open` is a dry run until you add `--apply`. To repair with a coding agent:

```sh
  --apply --test "pytest -q" --fix 'claude -p "$(cat "$RECALL_BRIEF")" --permission-mode acceptEdits'
```

The **check** runs in a checkout of each commit. It prints `path: reason` for every bad file and exits 1, or
exits 0 when clean. Any other exit code stops the recall. See `demo/check_units.py`.

## How it uses Meko

| Meko | Recall |
|---|---|
| Decision traces | Which session was given which memory, and when |
| Conversations | One per agent session. The commit hook logs each commit as a turn, closing its trace |
| Memory | Corrected in place, so every connected agent sees the new fact. Derived memories go on hold |
| Artifacts | The full recall record, as JSON |
| Its own traces | Each verdict is a turn with its reasoning, so the recall can itself be audited |

## Limits

- It needs Meko running locally. The memory ids it traces are in local Meko's trace; Meko Cloud has not been tested.
- A read proves an agent was *given* a memory, not that it used it. That is why the check decides.
- The check is only as good as you make it.
- Only commits made through a Recall session, on the current branch, are traced. If an agent reads the memory
  under a missing or different `conversation_id`, Recall can't tell which commits are its own. It warns at the
  commit and in the report, and lists the commits to check by hand.
- Only searches are traced. Meko does not log which memories `memory_get_all` or `memory_get_by_id` returned. The
  rules tell agents to search instead. If one doesn't, and the wrong memory could have been in the reply, Recall
  warns and lists the commits to check by hand.
- For a memory promoted to shared knowledge, Meko logs how many results a search returned, not which. Recall lists
  every session that may have read it and runs the check on their commits, but doesn't repair those by itself. For
  an exact trace, turn on **Keep call contents** in Meko's Settings before the agents work. Meko then stores what
  agents send and receive for 7 days.
- Meko can't edit a promoted memory. `--apply` saves and promotes the corrected text, then deletes the wrong one. The
  recall record keeps the old text.
- It cannot undo what the bad code already did in production, such as a wrong invoice that was sent.

## Tests

```sh
python3 -m unittest tests.test_recall
```
