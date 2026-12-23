"""One self-contained HTML page: what was wrong, who relied on it, what broke, what was done."""
from html import escape as e

CSS = """
:root{--bg:#f6f7f5;--fg:#1c2421;--dim:#5b6762;--line:#cfd6d2;--bad:#b3261e;--ok:#1f6f4a;--hold:#8a5a00;--card:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#141917;--fg:#e8ede9;--dim:#9aa7a1;--line:#35403b;--bad:#ff8a80;--ok:#7fd1a5;--hold:#f0bd62;--card:#1c2320}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}
main{max-width:980px;margin:0 auto;padding:40px 20px 64px}h1{font-size:32px;line-height:1.2;margin:0 0 20px;text-wrap:balance}
h2{font-size:20px;margin:40px 0 12px}code,pre{font:13px/1.5 ui-monospace,monospace}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.facts div{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:14px 16px}
.facts b{display:block;font-size:14px}.bad{color:var(--bad)}.ok{color:var(--ok)}.hold{color:var(--hold)}.dim{color:var(--dim)}
.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;min-width:680px}
th,td{text-align:left;vertical-align:top;padding:10px 12px 10px 0;border-bottom:1px solid var(--line)}th{font-size:14px;color:var(--dim)}
pre{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:14px}
.add{color:var(--ok)}.del{color:var(--bad)}
"""


def _diff(text):
    rows = []
    for line in text.splitlines():
        kind = "add" if line.startswith("+") and not line.startswith("+++") else \
               "del" if line.startswith("-") and not line.startswith("---") else ""
        rows.append(f'<span class="{kind}">{e(line)}</span>')
    return "<pre>" + "\n".join(rows) + "</pre>"


def render(plan):
    bad, fix = len(plan.defective), plan.result.get("repair", {})
    title = f"{bad} of {len(plan.verdicts)} exposed commits broke because of one wrong memory"
    rows = ""
    for v in plan.verdicts:
        colour = {"defective": "bad", "cleared": "ok"}.get(v.verdict, "dim")
        how = "Wrote it" if v.how == "wrote it" else "Read it directly" if v.hop == 1 else \
              f"Second-hand: read memory <code>{e(v.via[:8])}</code>, which was derived from it"
        found = "<br>".join(f"<code>{e(f)}</code> {e(r)}" for f, r in v.findings.items()) or \
                '<span class="dim">The check found nothing this commit broke</span>'
        rows += (f"<tr><td><code>{e(v.sha[:8])}</code><br>{e(v.subject)}</td><td>{e(v.agent)}</td>"
                 f'<td>{how}<br><span class="dim">{e(v.read_at[:19].replace("T", " "))} UTC</span></td>'
                 f'<td><b class="{colour}">{e(v.verdict.capitalize())}</b><br>{found}</td></tr>')
    held = set(plan.result.get("held", []))
    derived = "".join(
        f"<tr><td><code>{e(mid[:8])}</code></td><td>{e(m['agent'])}</td><td>{e(m['text'])}</td>"
        f'<td class="{"hold" if mid in held else "dim"}">{"On hold" if mid in held else "Unchanged"}</td></tr>'
        for mid, m in plan.derived.items())
    body = [f"<h1>{e(title)}</h1>",
            f'<div class="facts"><div><b class="bad">What the memory said</b>{e(plan.wrong)}</div>'
            f'<div><b class="ok">What is true</b>{e(plan.truth)}</div></div>',
            f"<p>{len(plan.readers)} agent sessions relied on this memory, written by {e(plan.writer)}. Of "
            f"{plan.commits_total} traced commits, {len(plan.verdicts)} were made after that.</p>",
            "<h2>Commits</h2><div class=wrap><table><tr><th>Commit</th><th>Agent</th><th>How it was exposed</th>"
            f"<th>Verdict</th></tr>{rows}</table></div>"]
    if derived:
        body.append("<h2>Memories written from it</h2><div class=wrap><table><tr><th>Memory</th><th>Agent</th>"
                    f"<th>Text</th><th>Now</th></tr>{derived}</table></div>")
    if plan.unlinked:
        body.append('<h2 class="hold">Not fully traced</h2><p>These agents had the memory, or may have had it, '
                    "in a way that can't be tied to their commits. The counts above may be too low. Commits marked in red broke something, but are not proven to come "
                    "from this memory, so they are not repaired. Check them by hand.</p><ul>" + "".join(
                        f"<li>{e(u['agent'])} {e(u['why'])} ({e(u['at'][:19].replace('T', ' '))} UTC). "
                        + ("May be affected:<br>" + "<br>".join(
                            f"<code class=\"{'bad' if c.get('findings') else 'ok'}\">{e(c['sha'][:8])}</code> {e(c['subject'])}"
                            + "".join(f" &mdash; <code>{e(f)}</code> {e(r)}" for f, r in c.get("findings", {}).items())
                            for c in u["commits"]) if u["commits"]
                           else "No untraced commit came after it.") + "</li>" for u in plan.unlinked) + "</ul>")
    if plan.untraced:
        body.append("<h2>Failing, but not explained by this memory</h2><ul>" + "".join(
            f"<li><code>{e(f)}</code> {e(r)}</li>" for f, r in plan.untraced.items()) + "</ul>")
    if fix.get("ok"):
        tests = "The check and the tests pass." if fix["tested"] else "The check passes. No tests were run."
        body.append(f"<h2>Repair</h2><p>On branch <code>{e(fix['branch'])}</code>, for a person to review. {tests}</p>{_diff(fix['diff'])}")
    elif fix:
        body.append(f'<h2>Repair</h2><p class="bad">Not repaired. {e(fix["why"])}</p>')
    elif not plan.result:
        body.append("<h2>Repair</h2><p>This is a dry run. Nothing has been changed.</p>")
    return (f'<!DOCTYPE html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f"<title>Recall {e(plan.id)}</title><style>{CSS}</style><main>{''.join(body)}"
            f'<p class="dim">Recall {e(plan.id)}, opened {e(plan.opened_at)}, memory <code>{e(plan.memory_id)}</code></p></main></html>')
