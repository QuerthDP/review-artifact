"""Moves the page's docs (comments, threads, changes) from commits a new PR head no longer has to the commits that
replace them, so a rebase, a reword or a split of the series loses no comment.

  reanchor.py <old diff.json> <new diff.json> <docs.json>

docs.json is {"comments": {id: doc}, "threads": {...}, "changes": {...}}; the diff files are mkdiff.py's output for the
old and the new series. Prints the writes as a JSON array of {op, col, id, data}. A doc on a commit the new series
still has is left alone. For the others, in order:

1. a doc on a line follows the text of that line: to the commit of the new series that adds it (removes it, for the old
   side), preferring the commit with the old commit's subject, with the line number it has there;
2. the commit with the old commit's subject (for a doc on a file, only if it touches the file);
3. the commit that carries most of the old commit's changed lines (of the doc's file, when it is on one), which finds
   the larger part of a commit that was split or renamed;
4. the latest commit touching the doc's file;
5. the commit at the old commit's place in the series, among the commits that change something.

A whole-commit change (reword, drop, or insert: a new commit after it) moves only by rule 2: without its commit it has
nothing to apply to. The first
hash a doc was anchored to stays in `staleCommit`. The later commits a change names in `later` (the commits that edit
its lines again, each with its own old and new lines) move by rule 2 as well."""
import json, sys


def line_text(commit, path, line, side):
    """The text and kind ('a', 'd' or 'c') of a line of a commit's diff; `line` counts in the new file, or the old one for LEFT."""
    key = 'o' if side == 'LEFT' else 'n'
    for f in commit.get('files') or []:
        if f.get('path') != path: continue
        for h in f.get('hunks') or []:
            for ln in h.get('lines') or []:
                if ln.get(key) == line and ln.get('t') in (('d', 'c') if side == 'LEFT' else ('a', 'c')): return ln.get('s'), ln.get('t')
    return None, None


def hits(commit, path, text, side):
    """(line number, kind) of every line of the commit's diff of `path` with that text, on that side."""
    key = 'o' if side == 'LEFT' else 'n'; out = []
    for f in commit.get('files') or []:
        if f.get('path') != path: continue
        for h in f.get('hunks') or []:
            for ln in h.get('lines') or []:
                if ln.get('s') == text and ln.get(key) is not None and ln.get('t') in (('d', 'c') if side == 'LEFT' else ('a', 'c')):
                    out.append((ln[key], ln['t']))
    return out


def changed(commit, path=None):
    """The lines a commit adds or removes, blank ones aside, as a list of (path, kind, text)."""
    return [(f.get('path'), ln['t'], ln['s'].strip()) for f in commit.get('files') or [] if not path or f.get('path') == path
            for h in f.get('hunks') or [] for ln in h.get('lines') or [] if ln.get('t') in ('a', 'd') and (ln.get('s') or '').strip()]


def most_of(was, new, path=None):
    """The commit of the new series sharing the most changed lines with the old commit; None when none shares any."""
    want = {}
    for x in changed(was, path): want[x] = want.get(x, 0) + 1
    best, score = None, 0
    for c in new:
        left, n = dict(want), 0
        for x in changed(c, path):
            if left.get(x): left[x] -= 1; n += 1
        if n > score: best, score = c, n
    return best


def touches(commit, path):
    return any(f.get('path') == path for f in commit.get('files') or [])


def place(doc, old, new):
    """The new commit, and line when it moved, for a doc anchored to a commit that is gone; None to leave it alone."""
    was = next((c for c in old if c['sha'] == doc.get('commit')), None)
    same = [c for c in new if was and c.get('subject') == was.get('subject')]
    same = same[0] if len(same) == 1 else None
    if doc.get('op') in ('reword', 'drop', 'insert'):
        return ({'commit': same['sha']} if same else None)
    path, line, side = doc.get('path'), doc.get('line'), doc.get('side') or 'RIGHT'
    if was and path and line:
        text, kind = line_text(was, path, line, side)
        if text is not None and text.strip():
            changed = 'd' if side == 'LEFT' else 'a'
            found = [(c, hits(c, path, text, side)) for c in new]
            # First the commits that make the change the line is part of; a comment on a line its commit only showed
            # may also land on a commit that only shows it.
            for want in ([changed] if kind == changed else [changed, 'c']):
                cands = [(c, [n for n, t in h if t == want]) for c, h in found]
                cands = [(c, ls) for c, ls in cands if ls]
                if not cands: continue
                c, lines = next((x for x in cands if same and x[0]['sha'] == same['sha']), cands[0] if want == changed else cands[-1])
                to = min(lines, key=lambda n: abs(n - line))
                out = {'commit': c['sha'], 'line': to}
                if doc.get('startLine'): out['startLine'] = max(1, doc['startLine'] + to - line)
                return out
    if same and (not path or touches(same, path)): return {'commit': same['sha']}
    if was:
        hit = most_of(was, new, path)
        if hit: return {'commit': hit['sha']}
    if path:
        hit = next((c for c in reversed(new) if touches(c, path)), None)
        if hit: return {'commit': hit['sha']}
    full = [c for c in new if c.get('files')] or new
    if not full: return None
    idx = old.index(was) if was else len(full) - 1
    return {'commit': full[min(idx, len(full) - 1)]['sha']}


def plan(old, new, docs):
    have = {c['sha'] for c in new}; writes = []
    def same(sha):  # the one commit of the new series with that old commit's subject
        was = next((c for c in old if c['sha'] == sha), None)
        hit = [c for c in new if was and c.get('subject') == was.get('subject')]
        return hit[0]['sha'] if len(hit) == 1 else sha
    for col, items in docs.items():
        for did, doc in (items or {}).items():
            to = {}
            if doc.get('commit') and doc['commit'] not in have:
                to = place(doc, old, new) or {}
                if to: to['staleCommit'] = doc.get('staleCommit') or doc['commit']
            later = doc.get('later') or []
            moved = [dict(e, commit=e['commit'] if e.get('commit') in have else same(e.get('commit'))) for e in later]
            if moved != later: to['later'] = moved
            if to: writes.append({'op': 'update', 'col': col, 'id': did, 'data': to})
    return writes


if __name__ == '__main__':
    if len(sys.argv) != 4: sys.exit(__doc__)
    old, new, docs = (json.load(open(p)) for p in sys.argv[1:4])
    json.dump(plan(old, new, docs), sys.stdout)
