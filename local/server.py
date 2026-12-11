"""Local review app: serves the review page (app/) on this machine and keeps its store, so git and GitHub work runs here.

  server.py <PR url | owner/repo#N> [--repo-dir DIR] [--port N] [--state DIR] [--session URL] [--open] [--detach] [--no-push]
  server.py <PR url | owner/repo#N> --stop [--state DIR]

--detach starts the server in its own session (it outlives the caller) and prints its info line once it listens; when a
server for the PR already runs, it is reused (the line says "reused": true). --port defaults to the first free one from
8765. --open opens the page in a browser tab. The server stops itself once the PR is closed.

The page is the same code as the claude.ai review artifact. The server stands in for the artifact platform: it keeps the
page's comments/threads/changes collections in <state>/db.json, and every request the page sends to Claude arrives here.
Mechanical requests run at once on this machine (accepting a change, Claude's or the viewer's own edit, on the review branch or to the PR description, pushing it to the user's fork,
GitHub sync, submitting the review, posting conversation replies). The rest (questions, change and revision requests,
feedback, review requests, a new PR head) go to <state>/inbox.jsonl, one JSON line each, for the Claude agent answering
the page: it takes them with "store.py next" and answers by writing docs back through store.py.

Pushes go only to the user's own fork (a remote whose owner is the user's login), never to the PR's upstream repository
or any repository of its owner. Listens on 127.0.0.1 only; POSTs need the X-Review header and a local Host."""
import calendar, json, os, re, shlex, shutil, signal, subprocess, sys, tempfile, threading, time, traceback, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

R = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(R, 'app')
argv = sys.argv[1:]
def opt(name, default=None):
    return argv[argv.index(name) + 1] if name in argv else default
m = re.search(r'github\.com/([^/]+)/([^/]+)/pull/(\d+)', argv[0]) or re.match(r'([^/\s]+)/([^#\s]+)#(\d+)$', argv[0])
if not m: sys.exit(__doc__)
OWNER, NAME, N = m[1], m[2], int(m[3]); SLUG = f'{OWNER}/{NAME}'
REPO_DIR = os.path.abspath(opt('--repo-dir', os.getcwd()))
PORT_OPT = opt('--port')
STATE = os.path.abspath(os.path.expanduser(opt('--state', f'~/.cache/review-artifact/{OWNER}_{NAME}_{N}')))
SESSION = opt('--session', '')
NO_PUSH = '--no-push' in argv  # for trying the server out: accepts stay on the local review branch
os.makedirs(STATE, exist_ok=True)
INFO = os.path.join(STATE, 'server.json')  # url, port and pid of the running server

def open_tab(url):
    subprocess.Popen(['xdg-open', url] if shutil.which('xdg-open') else ['python3', '-m', 'webbrowser', '-t', url],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

def running():
    """The info of a live server for this PR, or None."""
    try: info = json.load(open(INFO)); os.kill(info['pid'], 0)
    except (OSError, ValueError, KeyError): return None
    try:
        with urllib.request.urlopen(info['url'] + 'api/ping', timeout=5) as r:
            return info if json.load(r).get('pr') == f'{SLUG}#{N}' else None
    except Exception: return None

if '--stop' in argv:
    info = running()
    if info: os.kill(info['pid'], signal.SIGTERM); print('stopped', info['url'])
    else: print('not running')
    sys.exit(0)
if '--detach' in argv or '--open' in argv:
    info = running()
    if info:
        if '--open' in argv: open_tab(info['url'])
        print(json.dumps(dict(info, reused=True))); sys.exit(0)
if '--detach' in argv:
    try: os.remove(INFO)
    except FileNotFoundError: pass
    out = open(os.path.join(STATE, 'server.out'), 'w')
    child = subprocess.Popen([sys.executable, '-I', os.path.abspath(__file__)] + [a for a in argv if a != '--detach'], cwd=os.getcwd(),
                             stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.time() + 580
    while time.time() < deadline and child.poll() is None:
        try:
            info = json.load(open(INFO))
            if info.get('pid') == child.pid: print(json.dumps(info)); sys.exit(0)
        except (FileNotFoundError, ValueError): pass
        time.sleep(0.5)
    sys.exit('the server did not start:\n' + open(os.path.join(STATE, 'server.out')).read()[-2000:])
LOG = open(os.path.join(STATE, 'server.log'), 'a', buffering=1)
def log(*a): print(time.strftime('%H:%M:%S'), *a, file=LOG)

def run(*cmd, cwd=None, check=True, env=None, input=None):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors='replace', env=env, input=input)
    if check and r.returncode: raise RuntimeError(f"{' '.join(cmd[:4])}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout
def git(*a, check=True, cwd=None, env=None): return run('git', *a, cwd=cwd or REPO_DIR, check=check, env=env)
def gh_json(path): return json.loads(run('gh', 'api', path))

LOGIN = run('gh', 'api', 'user', '--jq', '.login').strip()
ENV = dict(os.environ, GH_LOGIN=LOGIN)

def remote_for(owner, name):
    """The remote of this clone that points at github.com/<owner>/<name>, or None."""
    for line in git('remote', '-v').splitlines():
        rem, url = line.split()[:2]
        mm = re.search(r'github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?$', url)
        if mm and mm[1].lower() == owner.lower() and mm[2].lower() == name.lower(): return rem
    return None
FORK = remote_for(LOGIN, NAME)  # the user's own fork: the only place pushes go
UPSTREAM_URL = f'https://github.com/{SLUG}'
BRANCH = f'review/pr-{N}'
WT = os.path.join(STATE, 'wt')

# ---- the page's store ------------------------------------------------------------------------------------------
COLS = ('comments', 'threads', 'changes')
DEL = {'__delete__': True}
lock = threading.Condition()
DB_PATH = os.path.join(STATE, 'db.json')
try: DB = json.load(open(DB_PATH))
except FileNotFoundError: DB = {'version': 0, 'docs': {c: {} for c in COLS}, 'docVersions': {c: {} for c in COLS}}
for c in COLS: DB['docs'].setdefault(c, {}); DB['docVersions'].setdefault(c, {})
REVIEW = {}  # the data the page renders, rebuilt for every new PR head

def save():
    tmp = DB_PATH + '.tmp'; json.dump(DB, open(tmp, 'w')); os.replace(tmp, DB_PATH)

def write_doc(op, col, did, data=None, if_version=None):
    """One write, under the lock. Returns False on a version conflict."""
    if col not in COLS: raise ValueError(f'unknown collection {col}')
    docs, vers = DB['docs'][col], DB['docVersions'][col]
    if if_version is not None and vers.get(did) != if_version: return False
    if op == 'delete': docs.pop(did, None); vers.pop(did, None)
    else:
        cur = {} if op == 'set' else dict(docs.get(did, {}))
        for k, v in (data or {}).items():
            if v == DEL: cur.pop(k, None)
            else: cur[k] = v
        if col == 'threads':
            at = taken_of(cur)
            if at: cur['takenAt'] = at
            else: cur.pop('takenAt', None)
        docs[did] = cur; vers[did] = vers.get(did, 0) + 1
    return True

def commit_writes(writes):
    """Applies ArtifactData-style writes ({op, collection|col, doc_id|id, data, if_version}) atomically enough for one user."""
    with lock:
        ok = [write_doc(w['op'], w.get('collection') or w.get('col'), w.get('doc_id') or w.get('id'), w.get('data'), w.get('if_version')) for w in writes]
        DB['version'] += 1; save(); lock.notify_all()
    return ok

def app_version():
    # The last commit touching the page code: a fix reaches open tabs once it is committed, not on every save.
    try: return subprocess.run(['git', '-C', R, 'log', '-1', '--format=%H', '--', 'app'], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError): return ''

def snapshot():
    return {'version': DB['version'], 'reviewVersion': REVIEW.get('reviewVersion'), 'ghVersion': REVIEW.get('ghVersion'), 'appVersion': app_version(), 'docs': DB['docs'], 'docVersions': DB['docVersions']}

# ---- PR data -----------------------------------------------------------------------------------------------------
def build():
    pr = gh_json(f'repos/{SLUG}/pulls/{N}')
    head, head_ref = pr['head']['sha'], pr['head']['ref']
    up = remote_for(OWNER, NAME) or UPSTREAM_URL
    git('fetch', '-q', up, f'+pull/{N}/head:refs/review-artifact/pr-{N}/head', f"+refs/heads/{pr['base']['ref']}:refs/review-artifact/pr-{N}/base")
    base = git('merge-base', f'refs/review-artifact/pr-{N}/base', head).strip()
    diff, ghp = os.path.join(STATE, 'diff.json'), os.path.join(STATE, 'gh.json')
    run(sys.executable, '-I', os.path.join(R, 'scripts/mkdiff.py'), REPO_DIR, base, head, diff)
    run(sys.executable, '-I', os.path.join(R, 'scripts/ghthreads.py'), REPO_DIR, SLUG, str(N), diff, ghp, env=ENV)
    json.dump({'repo_dir': REPO_DIR, 'repo': SLUG, 'pr': N, 'head': head, 'diff': diff, 'gh': ghp, 'login': LOGIN,
               'snapdir': os.path.join(STATE, 'ghsync-snapshots')}, open(os.path.join(STATE, 'ghsync.json'), 'w'))
    try: collapsed = json.load(open(os.path.join(STATE, 'collapsed.json')))
    except FileNotFoundError: collapsed = ['Cargo.lock', 'package-lock.json', 'yarn.lock', 'go.sum']
    REVIEW.update(reviewVersion=head, ghVersion=pr.get('updated_at') or '', ghSeen=pr.get('updated_at') or '', base=base, headRef=head_ref, headRepo=(pr['head']['repo'] or {}).get('full_name'), state=pr['state'],
                  data={'cfg': {'repo': SLUG, 'pr': N, 'session': SESSION, 'collapsed': collapsed, 'local': True, 'prBody': True},
                        'pr': {'title': pr['title'], 'author': pr['user']['login'], 'head': head},
                        'mine': pr['user']['login'] == LOGIN, 'commits': json.load(open(diff)), 'gh': json.load(open(ghp))})
    log('built', head[:10], 'base', base[:10])

def watch_app():
    # A committed fix to the page code (feedback) reaches open tabs at once: wake the long poll, which reloads the page.
    seen = app_version()
    while True:
        time.sleep(2)
        try:
            cur = app_version()
            if cur != seen:
                seen = cur; log('page code changed; reloading open tabs')
                with lock: DB['version'] += 1; lock.notify_all()
        except Exception as e: log('app watch failed:', e)

def watch_head():
    while True:
        time.sleep(60)
        try:
            head, state, updated = (run('gh', 'api', f'repos/{SLUG}/pulls/{N}', '--jq', '.head.sha + " " + .state + " " + .updated_at').split() + ['', '', ''])[:3]
            if state and state != 'open': return close_down()
            if head and head != REVIEW.get('reviewVersion'):
                old, was = REVIEW.get('reviewVersion'), REVIEW['data']['commits']; build()
                with lock: DB['version'] += 1; lock.notify_all()
                enqueue(lambda: head_moved(old, was))
            elif updated and updated != REVIEW.get('ghSeen'): refresh_gh(updated)
        except Exception as e: log('head check failed:', e)

def refresh_gh(updated):
    """The PR changed on GitHub without a new head (description or title edited, new comments or reviews): reload its
    GitHub data, and open tabs when it differs from what they show."""
    pr = gh_json(f'repos/{SLUG}/pulls/{N}')
    ghp = os.path.join(STATE, 'gh.json'); tmp = ghp + '.new'
    run(sys.executable, '-I', os.path.join(R, 'scripts/ghthreads.py'), REPO_DIR, SLUG, str(N), os.path.join(STATE, 'diff.json'), tmp, env=ENV)
    gh = json.load(open(tmp)); data = REVIEW['data']
    if gh == data['gh'] and pr['title'] == data['pr']['title']:
        os.remove(tmp); REVIEW['ghSeen'] = updated; return
    os.replace(tmp, ghp)
    with lock:
        data['gh'] = gh; data['pr']['title'] = pr['title']; REVIEW.update(ghVersion=updated, ghSeen=updated)
        DB['version'] += 1; lock.notify_all()
    log('GitHub data refreshed', updated)

def close_down():
    """The PR is closed: tell the agent, give it time to take the message, then stop."""
    to_claude(None, '[pr closed] the PR is closed; the server stops')
    deadline = time.time() + 600
    while time.time() < deadline and read_cursor() < len(inbox_lines()): time.sleep(5)
    time.sleep(3)  # let the response carrying the message reach the agent
    stop()

def stop(*_):
    try:
        if json.load(open(INFO)).get('pid') == os.getpid(): os.remove(INFO)
    except (OSError, ValueError): pass
    log('stopped'); os._exit(0)

# ---- requests to Claude --------------------------------------------------------------------------------------------
INBOX = os.path.join(STATE, 'inbox.jsonl')
CURSOR = os.path.join(STATE, 'inbox.cursor')  # how many inbox lines the agent has taken
seq = [int(time.time() * 1000)]
def to_claude(thread, text):
    with lock:
        seq[0] += 1; tid = thread or f'local_{seq[0]}'
        with open(INBOX, 'a') as f: f.write(json.dumps({'threadId': tid, 'text': text, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}) + '\n')
        QUEUED.add(tid); stamp({tid})
        lock.notify_all()
    return tid

def inbox_lines():
    try: return open(INBOX).read().splitlines()
    except FileNotFoundError: return []
def read_cursor():
    try: return int(open(CURSOR).read().strip() or 0)
    except (FileNotFoundError, ValueError): return 0

def sent_at(line):
    try: return calendar.timegm(time.strptime(json.loads(line)['at'], '%Y-%m-%dT%H:%M:%SZ'))
    except (ValueError, KeyError): return 0

# Shell thread ids with a request nobody has taken yet, and the ones an agent took (with the time). A conversation carries
# `takenAt` from the moment its request is taken until its next one arrives: the page shows it as being worked on.
QUEUED, TAKEN = {json.loads(x)['threadId'] for x in inbox_lines()[read_cursor():] if x.strip()}, {}
def taken_of(doc):
    tid = doc.get('shellThreadId')
    return None if tid in QUEUED else TAKEN.get(tid, doc.get('takenAt'))
def stamp(tids):
    with lock:
        w = [{'op': 'update', 'col': 'threads', 'id': i, 'data': {}} for i, d in DB['docs']['threads'].items() if d.get('shellThreadId') in tids and d.get('takenAt') != taken_of(d)]
        if w: commit_writes(w)

def peek_inbox(wait, grace=0):
    """Blocks up to `wait` seconds until requests nobody has taken are waiting, the oldest for `grace` seconds or more (an
    agent between two requests takes them at once, so the ones left then wait behind busy agents, or no agent runs);
    returns how many, taking none."""
    end = time.time() + max(0, min(wait, 570))
    with lock:
        while True:
            lines, cur = inbox_lines(), read_cursor()
            n, left = len(lines) - cur, end - time.time()
            due = grace - (time.time() - sent_at(lines[cur])) if n > 0 else 30
            if n > 0 and due <= 0: return {'pending': n}
            if left <= 0: return {'pending': 0}
            lock.wait(max(0.05, min(left, due, 30)))

def take_inbox(wait):
    """Blocks up to `wait` seconds for requests the agent has not taken yet; returns them and marks them taken."""
    end = time.time() + max(0, min(wait, 570))
    with lock:
        while True:
            lines, cur = inbox_lines(), read_cursor()
            left = end - time.time()
            if len(lines) > cur or left <= 0: break
            lock.wait(min(left, 30))
        open(CURSOR, 'w').write(str(len(lines)))
        took = [json.loads(x) for x in lines[cur:] if x.strip()]
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        for t in took: QUEUED.discard(t['threadId']); TAKEN[t['threadId']] = at
        stamp({t['threadId'] for t in took})
    return took

work = []; work_cv = threading.Condition()
def enqueue(job):
    with work_cv: work.append(job); work_cv.notify()
def worker():
    while True:
        with work_cv:
            while not work: work_cv.wait()
            job = work.pop(0)
        try: job()
        except Exception: log('job failed:', traceback.format_exc())

MECHANICAL = re.compile(r'^\[(accept change|revert change|push review branch|github sync|submit review|post conversation replies) ([^\]]*)\]\s*(.*)', re.S)
def route(thread, text):
    """Runs a mechanical request here; queues anything else for Claude. Returns the thread id the page keeps."""
    mm = MECHANICAL.match(text)
    if not mm: return to_claude(thread, text)
    kind, ident, rest = mm[1], mm[2].strip(), mm[3]
    tid = thread or f'local_{int(time.time() * 1000)}'
    if kind == 'accept change': enqueue(lambda: accept_change(ident))
    elif kind == 'revert change': enqueue(lambda: revert_change(ident))
    elif kind == 'push review branch': enqueue(lambda: push_review_branch(rest))
    elif kind == 'github sync': enqueue(github_sync)
    elif kind == 'submit review': enqueue(lambda: submit_review(rest))
    elif kind == 'post conversation replies': enqueue(lambda: post_conv_replies(re.findall(r'[\w-]+', rest)))
    return tid

# ---- GitHub sync and submit (the skill's ghsync.py) -----------------------------------------------------------------
def ghsync(*extra):
    d = os.path.join(STATE, 'docs'); shutil.rmtree(d, ignore_errors=True); os.makedirs(d)
    with lock:
        for did, doc in DB['docs']['comments'].items():
            json.dump({'data': doc, 'version': DB['docVersions']['comments'].get(did)}, open(os.path.join(d, did + '.json'), 'w'))
    for attempt in range(3):
        r = subprocess.run([sys.executable, '-I', os.path.join(R, 'scripts/ghsync.py'), os.path.join(STATE, 'ghsync.json'), d, *extra],
                           capture_output=True, text=True, env=ENV)
        log('ghsync', *extra, 'rc', r.returncode, r.stderr.strip()[-600:])
        if 'draft changed on GitHub during sync' in r.stdout + r.stderr and not extra: continue
        break
    out = r.stdout.strip().splitlines()
    writes = json.loads(out[-1]) if out and out[-1].startswith('[') else []
    if 'RESTORE FAILED' in r.stdout + r.stderr: to_claude(None, '[ghsync restore failed] tell the user; see ' + os.path.join(STATE, 'server.log'))
    ok = commit_writes(writes)
    if not all(ok):
        # What a sync recorded about GitHub (the draft comment it made, what it holds) already happened there: keep it
        # even when the page changed the doc meanwhile, or the next sync takes that comment for one made in GitHub's UI.
        keep = [{'op': 'update', 'col': 'comments', 'id': w['doc_id'], 'data': gh_facts(w['data'])} for w, k in zip(writes, ok)
                if not k and w['op'] == 'update' and gh_facts(w.get('data') or {})]
        with lock:
            keep = [w for w in keep if w['id'] in DB['docs']['comments']]
            if keep: commit_writes(keep)
        log('ghsync: some writes lost a version race; kept their GitHub state for', len(keep), 'doc(s); syncing again'); enqueue(github_sync)

GH_FACTS = ('inDraft', 'githubCommentId', 'githubPath', 'githubQuote', 'githubAnchor', 'githubBody', 'githubUrl', 'deferred', 'githubPlan')
def gh_facts(data):
    f = {k: v for k, v in data.items() if k in GH_FACTS}
    if data.get('status') == 'posted': f.update({k: data[k] for k in ('status', 'postedAt') if k in data})
    return f

def github_sync(): ghsync()

def submit_review(rest):
    head_line, _, summary = rest.partition('\n')
    ev = (re.search(r'event=(\w+)', head_line) or [None, 'COMMENT'])[1]
    if re.search(r'postConversationReplies=yes', head_line):
        post_conv_replies([i for i, d in DB['docs']['comments'].items() if d.get('status') == 'queued' and d.get('replyToConv')])
    f = tempfile.NamedTemporaryFile('w', delete=False, dir=STATE, suffix='.md'); f.write(summary.strip()); f.close()
    ghsync('--submit', ev, '--body-file', f.name)

def post_conv_replies(ids):
    for i in ids:
        d = DB['docs']['comments'].get(i)
        if not d or d.get('status') != 'queued' or not d.get('replyToConv'): continue
        body = f"In reply to [{d.get('convAuthor') or 'comment'}]({d['replyToConv']}):\n\n{d.get('body', '')}"
        try:
            url = run('gh', 'api', f'repos/{SLUG}/issues/{N}/comments', '-f', f'body={body}', '--jq', '.html_url').strip()
            commit_writes([{'op': 'update', 'col': 'comments', 'id': i, 'data': {'status': 'posted', 'githubUrl': url, 'syncPending': DEL}}])
        except Exception as e:
            commit_writes([{'op': 'update', 'col': 'comments', 'id': i, 'data': {'githubError': str(e)[:300]}}])

def gh_resolve(root_id, resolve):
    """Resolves (or reopens) one reviewer thread on GitHub, only when the user asks from the page. Returns isResolved."""
    t = next((t for t in REVIEW['data']['gh']['threads'] if t.get('rootCommentId') == root_id), None)
    if not t: raise ValueError('no such reviewer thread on this PR')
    q = '''query($o:String!,$n:String!,$p:Int!,$c:String){repository(owner:$o,name:$n){pullRequest(number:$p){
     reviewThreads(first:100,after:$c){pageInfo{hasNextPage endCursor} nodes{id comments(first:1){nodes{databaseId}}}}}}}'''
    tid, cur = None, None
    while not tid:
        args = ['gh', 'api', 'graphql', '-f', 'query=' + q, '-f', f'o={OWNER}', '-f', f'n={NAME}', '-F', f'p={N}'] + (['-f', f'c={cur}'] if cur else [])
        rt = json.loads(run(*args))['data']['repository']['pullRequest']['reviewThreads']
        tid = next((x['id'] for x in rt['nodes'] if x['comments']['nodes'] and x['comments']['nodes'][0]['databaseId'] == root_id), None)
        if tid or not rt['pageInfo']['hasNextPage']: break
        cur = rt['pageInfo']['endCursor']
    if not tid: raise RuntimeError('GitHub has no review thread starting with that comment')
    m = 'resolveReviewThread' if resolve else 'unresolveReviewThread'
    r = json.loads(run('gh', 'api', 'graphql', '-f', f'query=mutation($t:ID!){{{m}(input:{{threadId:$t}}){{thread{{isResolved}}}}}}', '-f', f't={tid}'))
    if r.get('errors'): raise RuntimeError('; '.join(e.get('message', '') for e in r['errors']))
    state = r['data'][m]['thread']['isResolved']
    t['resolved'] = state
    try: json.dump(REVIEW['data']['gh'], open(os.path.join(STATE, 'gh.json'), 'w'))
    except OSError: pass
    log('github thread', root_id, 'resolved' if state else 'reopened')
    return state

REACT_EMOJI = ('+1', '-1', 'laugh', 'hooray', 'confused', 'heart', 'rocket', 'eyes')
REACT_PATH = {'pull': 'pulls/comments/{}', 'issue': 'issues/comments/{}', 'pr': 'issues/{}'}

def gh_react(kind, rid, content, on):
    """Adds (or takes back) the user's reaction to one GitHub comment of this PR or to its description, only when the user
    asks from the page. Returns the comment's reaction counts and the user's own reactions, as GitHub has them after."""
    if kind not in REACT_PATH or content not in REACT_EMOJI: raise ValueError('unknown reaction')
    gh = REVIEW['data']['gh']
    items = [c for t in gh.get('threads', []) for c in t.get('comments', [])] + list(gh.get('conversation', [])) + [gh.get('description') or {}]
    item = next((c for c in items if (c.get('react') or {}) == {'kind': kind, 'id': rid}), None)
    if not item: raise ValueError('no such comment on this PR')
    base = f"repos/{SLUG}/{REACT_PATH[kind].format(rid)}/reactions"
    def mine(): return [r for page in json.loads(run('gh', 'api', '--paginate', '--slurp', base + '?per_page=100')) for r in page if (r.get('user') or {}).get('login') == LOGIN]
    if on: run('gh', 'api', '-X', 'POST', base, '-f', f'content={content}')
    else:
        for r in mine():
            if r['content'] == content: run('gh', 'api', '-X', 'DELETE', f"{base}/{r['id']}")
    roll = json.loads(run('gh', 'api', f"repos/{SLUG}/{REACT_PATH[kind].format(rid)}")).get('reactions') or {}
    item['reactions'] = {k: roll[k] for k in REACT_EMOJI if roll.get(k)}
    item['myReactions'] = sorted({r['content'] for r in mine()}) if item['reactions'] else []
    try: json.dump(gh, open(os.path.join(STATE, 'gh.json'), 'w'))
    except OSError: pass
    log('github reaction', kind, rid, content, 'added' if on else 'removed')
    return {'reactions': item['reactions'], 'myReactions': item['myReactions']}

# ---- the review branch: accepted changes, on the user's own PR -----------------------------------------------------
def wgit(*a, check=True, env=None): return git(*a, cwd=WT, check=check, env=env)

def ensure_worktree():
    if not os.path.isdir(WT):
        git('worktree', 'prune')
        if git('rev-parse', '--verify', '-q', f'refs/heads/{BRANCH}', check=False).strip(): git('worktree', 'add', '-q', WT, BRANCH)
        else: git('worktree', 'add', '-q', '-b', BRANCH, WT, REVIEW['reviewVersion'])
    wgit('rebase', '--abort', check=False)

def series():
    return [(s, wgit('log', '-1', '--format=%s', s).strip()) for s in wgit('rev-list', '--reverse', f"{REVIEW['base']}..HEAD").split()]

def target_of(sha):
    """The review-branch commit standing for the PR commit `sha` (rewritten by earlier accepts): same subject, else same place."""
    commits = REVIEW['data']['commits']
    idx = next((i for i, c in enumerate(commits) if c['sha'] == sha), None)
    if idx is None: raise RuntimeError('the change is on a commit that is no longer in the PR')
    ser = series(); subj = commits[idx]['subject']
    hits = [s for s, t in ser if t == subj]
    if len(hits) == 1: return hits[0], idx
    # By place, among the commits the PR has too: a commit an accepted change added to the series does not count.
    added = {subject_of(d) for d in DB['docs']['changes'].values() if d.get('op') == 'insert' and d.get('status') == 'accepted'}
    ser = [x for x in ser if x[1] not in added]
    if idx < len(ser): return ser[idx][0], idx
    raise RuntimeError('cannot find the commit on the review branch')

def subject_of(ch): return str(ch.get('message') or '').strip().split('\n')[0]

def editor_env(action, target, msgfile=None):
    env = dict(os.environ, GIT_SEQUENCE_EDITOR=' '.join(map(shlex.quote, [sys.executable, '-I', os.path.join(R, 'local/seqedit.py'), action, target])))
    env['GIT_EDITOR'] = ('cp ' + shlex.quote(msgfile)) if msgfile else 'true'
    return env

def block_at(lines, block, near):
    """Where `block` starts in `lines`: of the places that hold it, the one nearest to line `near`. None when none does."""
    k = len(block); hits = [i for i in range(len(lines) - k + 1) if lines[i:i + k] == block] if k else []
    return min(hits, key=lambda h: abs(h + 1 - (near or 0))) if hits else None

def replace_block(path, old, new, near):
    full = os.path.join(WT, path); lines = open(full).read().split('\n')
    i = block_at(lines, old, near)
    if i is None: raise RuntimeError('the lines to change are no longer there')
    lines[i:i + len(old)] = new; open(full, 'w').write('\n'.join(lines))

def wgitb(*a, input=None, env=None):
    """git in the worktree, bytes in and out: file contents and commit messages pass through untouched."""
    r = subprocess.run(('git',) + a, cwd=WT, capture_output=True, input=input, env=env)
    if r.returncode: raise RuntimeError(f"git {' '.join(a[:3])}: {r.stderr.decode(errors='replace').strip()[-400:]}")
    return r.stdout

def name_of(sha, subject=None):
    """A review-branch commit as the user knows it: the hash of the PR commit it stands for, when that is clear, and its subject."""
    subject = subject if subject is not None else wgit('log', '-1', '--format=%s', sha).strip()
    hits = [c['sha'] for c in REVIEW['data']['commits'] if c['subject'] == subject]
    return f'{(hits[0] if len(hits) == 1 else sha)[:10]} "{subject}"'

class FoldConflict(RuntimeError):
    """A later commit of the series edits the lines of a change again, so a three-way merge cannot carry the change through it."""

def with_blob(tree, mode, path, lines):
    """The tree `tree` with the file at `path` replaced by `lines`."""
    blob = wgitb('hash-object', '-w', '--stdin', input='\n'.join(lines).encode('utf-8', 'surrogateescape')).decode().strip()
    env = dict(os.environ, GIT_INDEX_FILE=os.path.join(STATE, 'snapshot.index'))
    wgit('read-tree', tree, env=env); wgit('update-index', '--cacheinfo', f'{mode},{blob},{path}', env=env)
    return wgit('write-tree', env=env).strip()

def recommit(sha, tree, parent):
    """The commit `sha` made again with `tree` on `parent`: message, author and both dates are kept."""
    head, _, message = wgitb('cat-file', 'commit', sha).partition(b'\n\n')
    who = dict(l.split(b' ', 1) for l in head.split(b'\n') if l.startswith((b'author ', b'committer ')))
    am = re.match(rb'(.*?) ?<(.*)> (\d+ [-+]\d+)$', who[b'author']); cm = re.match(rb'.* (\d+ [-+]\d+)$', who[b'committer'])
    txt = lambda b: b.decode('utf-8', 'surrogateescape')
    env = dict(os.environ, GIT_AUTHOR_NAME=txt(am[1]), GIT_AUTHOR_EMAIL=txt(am[2]), GIT_AUTHOR_DATE=txt(am[3]), GIT_COMMITTER_DATE=txt(cm[1]))
    return wgitb('commit-tree', tree, '-p', parent, input=message, env=env).decode().strip()

def apply_patch(tree, patch, reverse=False):
    """The tree `tree` with a patch (`git diff` output) applied to it, or taken out of it with `reverse`; made in an index of its own."""
    env = dict(os.environ, GIT_INDEX_FILE=os.path.join(STATE, 'snapshot.index'))
    wgit('read-tree', tree, env=env)
    try: wgitb('apply', '--cached', '--whitespace=nowarn', *(['-R'] if reverse else []), '-', input=(str(patch).rstrip('\n') + '\n').encode('utf-8', 'surrogateescape'), env=env)
    except RuntimeError as e: raise RuntimeError(f'the patch does not apply: {str(e)[-200:]}')
    return wgit('write-tree', env=env).strip()

def replay_later(ser, at, parent, path=None, variants=None):
    """Makes the commits after ser[at] again on `parent`, which stands for ser[at] now: each one as a three-way merge of
    what it changed, or, for a commit in `variants` ({sha: {patch}}), as that patch on its new parent. Returns the new
    tip. Raises FoldConflict, naming the commit, when a merge conflicts. A commit left with nothing to do is dropped."""
    tree_of = lambda c: wgit('rev-parse', f'{c}^{{tree}}').strip()
    for n, s in enumerate(ser[at + 1:]):
        prev = ser[at + n]
        if wgit('rev-parse', f'{s}^@').split() != [prev]: raise RuntimeError('the review branch is not a single line of commits')
        if variants and s in variants: tree = apply_patch(tree_of(parent), variants[s].get('patch') or '')
        else:
            r = subprocess.run(['git', 'merge-tree', '--write-tree', '--name-only', f'--merge-base={prev}', parent, s], cwd=WT, capture_output=True, text=True)
            out = r.stdout.split('\n')
            if r.returncode == 1:
                files = [f for f in out[1:out.index('')] if f] if '' in out else []
                raise FoldConflict(f"{name_of(s)} edits the same lines of {', '.join(files) or path or 'a file'} again, or the ones right next to them")
            if r.returncode: raise RuntimeError(f'git merge-tree: {(r.stderr or r.stdout).strip()[-300:]}')
            tree = out[0].strip()
        if tree == tree_of(parent) and tree_of(s) != tree_of(prev): continue  # the change did all this commit did
        parent = recommit(s, tree, parent)
    return parent

def insert_commit(ch, target):
    """Adds a commit to the series, right after `target`, with the doc's `message` and the user as author. Its content is
    `patch`, a `git diff`. Usually the patch applies to the target's tree, and the later commits are replayed on the new
    commit as three-way merges; one that conflicts needs an entry in `later` ({commit, patch}: what it changes, as a
    diff against its new parent). With `split` the patch is a part of the target commit that moves into the new one:
    the target is made again without it, the new commit has the tree the target had, and the later commits follow as
    they are."""
    message, patch = str(ch.get('message') or '').strip(), ch.get('patch') or ''
    if not message or not str(patch).strip(): raise RuntimeError('a new commit needs a message and a patch')
    ser = [s for s, _ in series()]; at = ser.index(target)
    tree = wgit('rev-parse', f'{target}^{{tree}}').strip(); was = wgit('rev-parse', f'{target}^').strip()
    commit = lambda t, p: wgitb('commit-tree', t, '-p', p, input=(message + '\n').encode('utf-8', 'surrogateescape')).decode().strip()
    if ch.get('split'):
        less = apply_patch(tree, patch, reverse=True)
        if less == tree: raise RuntimeError('the patch takes nothing out of the commit')
        parent = commit(tree, recommit(target, less, was))
    else:
        more = apply_patch(tree, patch)
        if more == tree: raise RuntimeError('the patch changes nothing')
        parent = commit(more, target)
    variants = {}
    for e in ch.get('later') or []:
        s = target_of(e['commit'])[0]
        if s not in ser[at + 1:]: raise RuntimeError(f"`later` names {str(e.get('commit'))[:10]}, which does not come after the new commit")
        variants[s] = e
    wgit('reset', '-q', '--hard', replay_later(ser, at, parent, None, variants))

def carry_change(ch, target):
    """Folds a line change into its own commit and carries it through the later ones, as a rebase would, without touching
    the worktree until every commit is made: the commit's own version of the file gets the new lines, then each later
    commit is replayed on the result as a three-way merge of what it changed. So a later commit that edits other lines
    of the changed block (the block may be wider than what really changes in it) needs nothing said about it. Returns
    False, with nothing done, when the commit does not have the old lines. Raises FoldConflict, naming the commit, when
    a later commit edits the very lines the change edits, or the ones right next to them: only then are `later`
    variants needed. A later commit the change leaves with nothing to do is dropped."""
    path = ch['path']; old, new = ch.get('old') or [], ch.get('new') or []
    ser = [s for s, _ in series()]; at = ser.index(target)
    ent = wgit('ls-tree', target, '--', path).split()
    if not ent or not old: return False
    lines = wgitb('cat-file', 'blob', ent[2]).decode('utf-8', 'surrogateescape').split('\n')
    i = block_at(lines, old, ch.get('startLine') or ch.get('line'))
    if i is None: return False
    tree_of = lambda c: wgit('rev-parse', f'{c}^{{tree}}').strip()
    was = wgit('rev-parse', f'{target}^').strip()
    for n, s in enumerate(ser[at:]):
        if wgit('rev-parse', f'{s}^@').split() != [ser[at + n - 1] if n else was]: raise RuntimeError('the review branch is not a single line of commits')
    lines[i:i + len(old)] = new
    parent = recommit(target, with_blob(tree_of(target), ent[0], path, lines), was)
    parent = replay_later(ser, at, parent, path)
    wgit('reset', '-q', '--hard', parent)
    return True

def rewrite_snapshots(ch, target):
    """Applies a change whose lines later commits of the series edit again. Such a change cannot be folded in as a fixup:
    replaying the later commits conflicts on those lines. Its doc says in `later` ([{commit, old, new}]) how the lines
    read in each such commit before and after the change. Every commit from the change's own on is made again with its
    own version of the file rewritten: the doc's old lines become its new ones, and from each commit `later` names on,
    that entry's old lines become that entry's new ones (an entry without old lines: from there on the lines are gone
    and nothing is replaced). The old lines must be there, nearest to the change's line as in replace_block; a commit
    that already has the new ones is left as it is; anything else fails, naming the commit. Messages, authors, dates
    and all other files are kept. The branch moves only once every commit is made."""
    path = ch['path']; ser = [s for s, _ in series()]; at = ser.index(target)
    variants = {}
    for e in ch['later']:
        s = target_of(e['commit'])[0]
        if s not in ser[at + 1:]: raise RuntimeError(f"`later` names {str(e.get('commit'))[:10]}, which does not come after the change's own commit")
        variants[s] = e
    parent = wgit('rev-parse', f'{target}^').strip(); pair = ch
    for n, s in enumerate(ser[at:]):
        if wgit('rev-parse', f'{s}^@').split() != [ser[at + n - 1] if n else parent]: raise RuntimeError('the review branch is not a single line of commits')
        pair = variants.get(s, pair); old, new = pair.get('old') or [], pair.get('new') or []
        tree = wgit('rev-parse', f'{s}^{{tree}}').strip()
        if old:
            ent = wgit('ls-tree', s, '--', path).split()
            if not ent: raise RuntimeError(f'{name_of(s)} has no {path}: it needs its own entry in `later`')
            lines = wgitb('cat-file', 'blob', ent[2]).decode('utf-8', 'surrogateescape').split('\n')
            near = pair.get('startLine') or pair.get('line') or ch.get('startLine') or ch.get('line')
            i = block_at(lines, old, near)
            if i is not None:
                lines[i:i + len(old)] = new; tree = with_blob(tree, ent[0], path, lines)
            elif not new or block_at(lines, new, near) is None:
                raise RuntimeError(f'{name_of(s)} edits these lines of {path} again: it has neither the old lines nor the new ones, so it needs its own entry in `later`')
        parent = recommit(s, tree, parent)
    wgit('reset', '-q', '--hard', parent)

def keep_version():
    """Keeps the review branch as it is now as review/pr-<N>-v<k> (next free k) and returns that name."""
    k = 1
    while git('rev-parse', '--verify', '-q', f'refs/heads/{BRANCH}-v{k}', check=False).strip(): k += 1
    keep = f'{BRANCH}-v{k}'; git('branch', keep, BRANCH); return keep
def vnum(keep):
    mm = re.search(r'-v(\d+)$', keep or ''); return int(mm[1]) if mm else -1

def apply_change(cid, ch):
    """Folds one change into its commit on the review branch (worktree at WT); returns the doc fields it sets."""
    target, idx = target_of(ch['commit'])
    if ch.get('op') == 'insert': insert_commit(ch, target)
    elif ch.get('op') in ('drop', 'reword'):
        msg = None
        if ch['op'] == 'reword':
            msg = os.path.join(STATE, f'msg-{cid}.txt'); open(msg, 'w').write(ch.get('message', '').rstrip() + '\n')
        wgit('rebase', '-q', '-i', REVIEW['base'], env=editor_env(ch['op'], target, msg))
    elif ch.get('later'): rewrite_snapshots(ch, target)
    elif carry_change(ch, target): pass
    else:  # the lines are not in the change's own commit: a change written against the tip of the branch
        replace_block(ch['path'], ch.get('old') or [], ch.get('new') or [], ch.get('startLine') or ch.get('line'))
        wgit('add', '--', ch['path'])
        wgit('commit', '-q', f'--fixup={target}')
        wgit('rebase', '-q', '-i', '--autosquash', '--empty=drop', REVIEW['base'], env=dict(os.environ, GIT_SEQUENCE_EDITOR='true', GIT_EDITOR='true'))
    new_commit = next((s for s, t in series() if t == (subject_of(ch) if ch.get('op') in ('reword', 'insert') else REVIEW['data']['commits'][idx]['subject'])), None)
    data = {'applied': True, 'status': 'accepted', 'branch': BRANCH, 'error': DEL, 'conflict': DEL}
    if new_commit and ch.get('op') != 'drop': data['newCommit'] = new_commit
    return data

def compare_url():
    """GitHub's page of what the review branch changes against the PR as pushed: the two tips compared directly (two
    dots; three would show everything since the merge base, the whole PR), in the repository that has the PR's branch."""
    return f"https://github.com/{REVIEW.get('headRepo') or SLUG}/compare/{REVIEW['headRef']}..{LOGIN}:{BRANCH}"

def fix_compare_links():
    """Docs written by an earlier version carry a link that compares in the wrong repository, with three dots."""
    url = compare_url()
    writes = [{'op': 'update', 'col': 'changes', 'id': i, 'data': {'compareUrl': url}} for i, d in DB['docs']['changes'].items() if d.get('compareUrl') and d['compareUrl'] != url]
    if writes: commit_writes(writes)

def push_branch(datas):
    """Pushes the review branch to the user's fork with lease and adds the commit and compare links to each doc's fields."""
    if not FORK or NO_PUSH: return
    git('fetch', '-q', FORK, f'+refs/heads/{BRANCH}:refs/remotes/{FORK}/{BRANCH}', check=False)  # the lease compares with what the fork has now
    git('push', '-q', '--force-with-lease', FORK, f'{BRANCH}:{BRANCH}')
    for data in datas:
        if data.get('newCommit'): data['commitUrl'] = f"https://github.com/{LOGIN}/{NAME}/commit/{data['newCommit']}"
        data['compareUrl'] = compare_url()

def text_of(v): return v if isinstance(v, str) else '\n'.join(v or [])

def write_description(frm, to):
    """Replaces the PR description with `to`, only on the user's own PR and only while GitHub still has `frm` (line ends
    and trailing blank space aside), then reloads the page's GitHub data."""
    if not REVIEW['data']['mine']: raise RuntimeError('only the description of your own PR can be changed')
    norm = lambda t: (t or '').replace('\r\n', '\n').rstrip()
    if norm(gh_json(f'repos/{SLUG}/pulls/{N}').get('body')) != norm(frm):
        raise RuntimeError('the description changed on GitHub since this text was proposed; ask Claude to revise it')
    pr = json.loads(run('gh', 'api', '-X', 'PATCH', f'repos/{SLUG}/pulls/{N}', '-f', f'body={to}'))
    try: refresh_gh(pr.get('updated_at') or '')
    except Exception as e: log('GitHub data refresh after the description edit failed:', e)

def accept_description(cid, ch):
    try:
        write_description(text_of(ch.get('old')), text_of(ch.get('new')))
        commit_writes([{'op': 'update', 'col': 'changes', 'id': cid, 'data': {'status': 'accepted', 'applied': True, 'error': DEL}}])
        log('PR description replaced by', cid)
    except Exception as e:
        commit_writes([{'op': 'update', 'col': 'changes', 'id': cid, 'data': {'status': 'failed', 'applied': DEL, 'error': str(e)[:300]}}])
        log('description change failed', cid, e)

def revert_description(cid, ch):
    try:
        write_description(text_of(ch.get('new')), text_of(ch.get('old')))
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        commit_writes([{'op': 'update', 'col': 'changes', 'id': cid, 'data': {'status': 'proposed', 'revertedAt': at, 'applied': DEL, 'decidedAt': DEL, 'autoApplied': DEL, 'reverting': DEL, 'revertError': DEL, 'error': DEL}}])
        log('PR description restored from', cid)
    except Exception as e:
        commit_writes([{'op': 'update', 'col': 'changes', 'id': cid, 'data': {'reverting': DEL, 'revertError': str(e)[:300]}}])
        log('description revert failed', cid, e)

def accept_change(cid):
    ch = DB['docs']['changes'].get(cid)
    if not ch or ch.get('applied') or ch.get('status') not in ('accepted', 'accepting'): return
    if ch.get('op') == 'description': return accept_description(cid, ch)
    if not REVIEW['data']['mine']:
        if not ch.get('commentId'): to_claude(None, f'[accept change {cid}] someone else\'s PR, change accepted without a suggestion comment')
        return
    keep = None
    try:
        ensure_worktree()
        keep = keep_version()
        data = apply_change(cid, ch)
        data['keptAs'] = keep  # the branch as it was before this change: a Revert starts from it
        push_branch([data])
        commit_writes([{'op': 'update', 'col': 'changes', 'id': cid, 'data': data}])
        log('accepted', cid, 'on', BRANCH)
    except Exception as e:
        wgit('rebase', '--abort', check=False)
        if keep: wgit('reset', '-q', '--hard', keep, check=False)
        # A later commit editing the very lines of the change is nothing the viewer did wrong: Claude is asked to say how
        # those lines must read in the later commits (`later`) and to apply the change again. Asked once: a Retry of the
        # same lines within a few minutes does not ask again.
        why = str(e) if isinstance(e, FoldConflict) else None
        commit_writes([{'op': 'update', 'col': 'changes', 'id': cid, 'data': {'status': 'failed', 'error': (why + ', so the later commit has to be adapted by hand.') if why else str(e)[:300], 'conflict': True if why else DEL}}])
        log('accept failed', cid, e)
        sig = json.dumps([ch.get('old'), ch.get('new'), ch.get('patch'), ch.get('later')])
        if why and not (ASKED.get(cid, (None, 0))[0] == sig and time.time() - ASKED[cid][1] < 300):
            ASKED[cid] = (sig, time.time()); to_claude(None, f'[fold conflict {cid}] {why}')

ASKED = {}  # change id -> (its lines, when) of the last [fold conflict] sent to Claude

def revert_change(cid):
    """Undoes a change and every other change of its request (same thread) as if they had never been accepted: resets the
    review branch to the version kept before the first of them and folds in again, in order, the changes accepted after it.
    They go back to proposed. If a later change no longer applies without them, nothing changes and the card says why."""
    changes = DB['docs']['changes']; ch = changes.get(cid)
    if not ch or not ch.get('reverting'): return
    if ch.get('op') == 'description': return revert_description(cid, ch)
    tid = ch.get('threadId')
    group = [i for i, d in changes.items() if i == cid or (tid and d.get('threadId') == tid and d.get('status') == 'accepted' and d.get('applied') and d.get('op') != 'description')]
    clear = lambda extra: [{'op': 'update', 'col': 'changes', 'id': i, 'data': dict({'reverting': DEL}, **extra)} for i in group]
    applied = {i: d for i, d in changes.items() if d.get('status') == 'accepted' and d.get('applied') and d.get('op') != 'description'}
    why = (None if REVIEW['data']['mine'] else 'only a change on your own PR can be reverted') or \
          next((f'{i} is not on the review branch' for i in group if i not in applied), None) or \
          next((f'{i} was accepted before Revert existed, so its place in the series is not known' for i, d in applied.items() if not d.get('keptAs')), None)
    if why: commit_writes(clear({'revertError': why})); log('revert refused', cid, why); return
    start = min(vnum(applied[i]['keptAs']) for i in group)
    later = sorted((x for x in applied.items() if x[0] not in group and vnum(x[1]['keptAs']) > start), key=lambda x: vnum(x[1]['keptAs']))
    backup = None
    try:
        ensure_worktree()
        backup = keep_version()
        wgit('reset', '-q', '--hard', next(applied[i]['keptAs'] for i in group if vnum(applied[i]['keptAs']) == start))
        writes, datas = [], []
        for i, d in later:
            keep = keep_version()
            try: data = apply_change(i, d)
            except Exception as e: raise RuntimeError(f'{i}, accepted after it, does not apply without it ({str(e)[:120]}); revert that one first')
            data['keptAs'] = keep; datas.append(data); writes.append({'op': 'update', 'col': 'changes', 'id': i, 'data': data})
        push_branch(datas)
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        writes += clear({'status': 'proposed', 'revertedAt': at, 'applied': DEL, 'newCommit': DEL, 'commitUrl': DEL, 'keptAs': DEL, 'decidedAt': DEL, 'autoApplied': DEL, 'revertError': DEL, 'error': DEL})
        writes += [{'op': 'update', 'col': 'changes', 'id': i, 'data': {'revertError': DEL}} for i, d in applied.items() if i not in group and d.get('revertError')]
        commit_writes(writes)
        log('reverted', ', '.join(group), 'on', BRANCH, '; reapplied', len(later))
    except Exception as e:
        wgit('rebase', '--abort', check=False)
        if backup: wgit('reset', '-q', '--hard', backup, check=False)
        commit_writes(clear({'revertError': str(e)[:300]}))
        log('revert failed', cid, e)

def reanchor(was):
    """Moves the docs on commits the series no longer has to the commits that replace them (scripts/reanchor.py), so a
    rebase, a reword or a split loses no comment. `was` is the series the page showed before; a commit older than that
    is known by its subject alone, as long as the clone still has it."""
    have = {c['sha'] for c in REVIEW['data']['commits']}
    with lock: docs = json.loads(json.dumps(DB['docs']))
    gone = {x for col in COLS for d in docs[col].values() for x in [d.get('commit')] + [e.get('commit') for e in d.get('later') or []] if x and x not in have}
    if not gone: return
    was = was + [{'sha': s, 'subject': git('log', '-1', '--format=%s', s, check=False).strip(), 'files': []} for s in sorted(gone - {c['sha'] for c in was})]
    tmp = tempfile.mkdtemp(prefix='reanchor-', dir=STATE)
    try:
        old, cur = os.path.join(tmp, 'old.json'), os.path.join(tmp, 'docs.json')
        json.dump(was, open(old, 'w')); json.dump(docs, open(cur, 'w'))
        writes = json.loads(run(sys.executable, '-I', os.path.join(R, 'scripts/reanchor.py'), old, os.path.join(STATE, 'diff.json'), cur))
    finally: shutil.rmtree(tmp, ignore_errors=True)
    if writes: commit_writes(writes); log('moved', len(writes), 'doc(s) to the commits of the new series')

def tidy(t): return '\n'.join(x.rstrip() for x in (t or '').strip().split('\n'))
def message_of(c): return tidy('\n\n'.join(x for x in (c.get('subject'), c.get('body')) if x))

def merge_message(base, ours, theirs):
    """The message `ours` with the change from `base` to `theirs` made in it too, merged as git merges the lines of a
    file. None when both rewrote the same lines differently."""
    tmp = tempfile.mkdtemp(prefix='message-', dir=STATE)
    try:
        files = [os.path.join(tmp, n) for n in ('ours', 'base', 'theirs')]
        for f, t in zip(files, (ours, base, theirs)): open(f, 'w').write(tidy(t) + '\n')
        r = subprocess.run(['git', 'merge-file', '-p'] + files, capture_output=True, text=True, errors='replace')
    finally: shutil.rmtree(tmp, ignore_errors=True)
    if not 0 <= r.returncode <= 127: raise RuntimeError(f'git merge-file: {r.stderr.strip()[-300:]}')
    return None if r.returncode else tidy(r.stdout)

def message_plan(pending):
    """What a new head makes of the accepted message changes. Each holds a whole message and the one it was written for
    (`oldMessage`), the message its commit had on the review branch then, so those of one commit are steps on top of
    one another. A step is not compared or folded in as a whole message: the head may have rewritten other lines of the
    message, and they must stay. The steps up to the last one whose message, merged from the first step's old one, adds
    nothing to the head's message are landed. Each later step is merged with the message as it stands, from its own old
    one. Returns, by change id, ('landed',) when nothing is left to add, ('stale', why) when the head rewrote the same
    lines, or ('fold', message, old message): the message to fold in and the one it replaces. A commit the head no
    longer has, or with a change without `oldMessage`, is left out: its changes are compared and folded in whole."""
    groups, plan = {}, {}
    for i, d in pending:
        if d.get('op') == 'reword': groups.setdefault(d.get('commit'), []).append((i, d))
    for sha, group in groups.items():
        c = next((c for c in REVIEW['data']['commits'] if c['sha'] == sha), None)
        if not c or not all(d.get('oldMessage') for _, d in group): continue
        head = on = message_of(c); base = group[0][1]['oldMessage']
        has = max((n for n, (_, d) in enumerate(group, 1) if merge_message(base, head, d.get('message')) == head), default=0)
        for n, (i, d) in enumerate(group, 1):
            m = on if n <= has else merge_message(d['oldMessage'], on, d.get('message'))
            if m is None: plan[i] = ('stale', 'the PR head rewrote the same lines of this message')
            elif m == on: plan[i] = ('landed',)
            else: plan[i] = ('fold', m, on); on = m
    return plan

def in_head(ch):
    """Whether the PR head already has an accepted change: its new message, no commit to drop, or its new lines where
    the old ones were."""
    commits = REVIEW['data']['commits']
    if ch.get('op') == 'reword': return any(message_of(c) == tidy(ch.get('message')) for c in commits)
    if ch.get('op') == 'drop': return not any(c['sha'] == ch.get('commit') for c in commits)
    if ch.get('op') == 'insert': return any(c.get('subject') == subject_of(ch) for c in commits)
    # A change carried through later commits shows in the head as its last variant; when the lines are gone from some
    # commit on, as the variant before that, in the commit before it.
    rev, pair = REVIEW['reviewVersion'], ch
    for e in ch.get('later') or []:
        if not e.get('old'):
            if any(c['sha'] == e.get('commit') for c in commits): rev = e['commit'] + '^'
            break
        pair = e
    near = pair.get('startLine') or pair.get('line') or ch.get('startLine') or ch.get('line') or 0
    def has(rev):
        text = git('show', f"{rev}:{ch['path']}", check=False).split('\n')
        def at(block):
            hits = [i for i in range(len(text) - len(block) + 1) if text[i:i + len(block)] == block] if block else []
            return min((abs(i + 1 - near) for i in hits), default=None)
        new, old = at(pair.get('new') or []), at(pair.get('old') or [])
        if not pair.get('new'): return old is None
        return new is not None and (old is None or new <= old)
    # A change without `later` was folded into its own commit, and the later commits may have edited other lines of its
    # block since: it is looked for in that commit first, then at the tip (a change written against the tip).
    own = [ch['commit']] if not ch.get('later') and any(c['sha'] == ch.get('commit') for c in commits) else []
    return any(has(r) for r in own + [rev])

def restart_review_branch():
    """On the viewer's own PR the review branch starts again from the new PR head, so the next accept never builds on a
    series the PR no longer has. The accepted changes the head does not have yet are folded in again, in the order they
    were accepted; one the head already has becomes landed and one that no longer applies becomes stale. A message
    change is merged with the head's message (message_plan); its doc then holds the merged message. The branch as it
    was is kept as review/pr-<N>-v<k>. Returns what to tell Claude."""
    if not REVIEW['data']['mine']: return ''
    pending = sorted(((i, d) for i, d in DB['docs']['changes'].items() if d.get('status') == 'accepted' and d.get('applied') and d.get('op') != 'description'),
                     key=lambda x: vnum(x[1].get('keptAs')))
    if not pending and not git('rev-parse', '--verify', '-q', f'refs/heads/{BRANCH}', check=False).strip(): return ''
    head = REVIEW['reviewVersion']
    ensure_worktree()
    if not pending and wgit('rev-parse', 'HEAD').strip() == head: return ''
    plan = message_plan(pending)
    keep_version()
    wgit('reset', '-q', '--hard', head)
    writes, datas, landed, kept, stale = [], [], [], [], []
    off = {'applied': DEL, 'newCommit': DEL, 'commitUrl': DEL, 'compareUrl': DEL, 'keptAs': DEL}
    for i, d in pending:
        todo = plan.get(i) or (('landed',) if in_head(d) else ('fold',))
        if todo[0] == 'landed':
            landed.append(i); writes.append({'op': 'update', 'col': 'changes', 'id': i, 'data': {'status': 'landed', 'error': DEL}}); continue
        if todo[0] == 'stale':
            stale.append(i); writes.append({'op': 'update', 'col': 'changes', 'id': i, 'data': dict(off, status='stale', error=f'no longer applies to the new PR head: {todo[1]}')}); continue
        merged = dict(zip(('message', 'oldMessage'), todo[1:]))
        keep = keep_version()
        try:
            data = dict(apply_change(i, dict(d, **merged)), keptAs=keep, **merged)
            kept.append(i); datas.append(data); writes.append({'op': 'update', 'col': 'changes', 'id': i, 'data': data})
        except Exception as e:
            wgit('rebase', '--abort', check=False); wgit('reset', '-q', '--hard', keep, check=False)
            stale.append(i); writes.append({'op': 'update', 'col': 'changes', 'id': i, 'data': dict(off, status='stale', error=f'no longer applies to the new PR head: {str(e)[:200]}')})
    push_branch(datas)
    if writes: commit_writes(writes)
    log('review branch restarted from', head[:10], '; landed', len(landed), ', folded in again', len(kept), ', stale', len(stale))
    said = [f'{n} ({", ".join(ids)})' for n, ids in (('landed', landed), ('folded into the review branch again, still to be pushed', kept), ('stale, no longer applying', stale)) if ids]
    return ' The review branch starts again from it' + ('; accepted changes: ' + '; '.join(said) if said else '') + '.'

def head_moved(old, was):
    """The PR head moved and the page data is rebuilt: keeps what the viewer did on the page (their comments and
    conversations, and the changes they accepted but did not push yet), then tells Claude."""
    head = REVIEW['reviewVersion']; note = ''
    try: reanchor(was)
    except Exception as e: log('moving the docs to the new series failed:', e)
    try: note = restart_review_branch()
    except Exception as e:
        log('review branch restart failed:', e)
        note = f' The review branch could not be restarted from it ({str(e)[:200]}); tell the user.'
    to_claude(None, f'[new head {head}] the PR head moved from {old}.{note}')

def push_review_branch(rest):
    ids = re.findall(r'[\w-]+', rest.split('(', 1)[1]) if '(' in rest else []
    repo = REVIEW.get('headRepo') or ''
    if not FORK or repo.lower() != f'{LOGIN}/{NAME}'.lower():
        to_claude(None, f'[push review branch refused] the PR head branch is on {repo or "an unknown repository"}, not on the fork {LOGIN}/{NAME}; tell the user')
        return
    if NO_PUSH: log('--no-push: not pushing', BRANCH); return
    git('push', '-q', f"--force-with-lease={REVIEW['headRef']}:{REVIEW['reviewVersion']}", FORK, f"{BRANCH}:{REVIEW['headRef']}")
    log('pushed', BRANCH, 'onto', REVIEW['headRef'])
    commit_writes([{'op': 'update', 'col': 'changes', 'id': i, 'data': {'status': 'landed'}} for i in ids if i in DB['docs']['changes']])

# ---- HTTP ----------------------------------------------------------------------------------------------------------
TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8'}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, body, ctype='application/json'):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header('content-type', ctype); self.send_header('cache-control', 'no-cache'); self.send_header('cache-control', 'no-store')
        self.send_header('content-length', str(len(b))); self.end_headers(); self.wfile.write(b)
    def local_host(self): return (self.headers.get('host') or '').split(':')[0] in ('127.0.0.1', 'localhost')
    def do_GET(self):
        if not self.local_host(): return self.send(403, {'error': 'bad host'})
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == '/api/ping': return self.send(200, {'pr': f'{SLUG}#{N}', 'pid': os.getpid()})
        if u.path == '/api/review': return self.send(200, dict(REVIEW['data'], reviewVersion=REVIEW['reviewVersion'], ghVersion=REVIEW.get('ghVersion'), appVersion=app_version()))
        if u.path == '/api/db':
            since = int((q.get('since') or ['-1'])[0])
            with lock:
                lock.wait_for(lambda: DB['version'] > since, timeout=25)
                return self.send(200, snapshot())
        name = 'index.html' if u.path in ('/', '/index.html') else u.path.lstrip('/')
        if name in ('index.html', 'app.js', 'loader.js'):
            return self.send(200, open(os.path.join(APP, name), 'rb').read(), TYPES[os.path.splitext(name)[1]])
        self.send(404, {'error': 'not found'})
    def do_POST(self):
        if not self.local_host() or not self.headers.get('x-review'): return self.send(403, {'error': 'forbidden'})
        body = json.loads(self.rfile.read(int(self.headers.get('content-length') or 0)) or b'{}')
        try:
            if self.path == '/api/db':
                writes = body['writes'] if body.get('op') == 'batch' else [body]
                ok = commit_writes(writes)
                with lock: return self.send(200, dict(snapshot(), ok=ok))
            if self.path == '/api/pending':
                return self.send(200, peek_inbox(float(body.get('wait') or 0), float(body.get('grace') or 0)))
            if self.path == '/api/inbox':
                return self.send(200, take_inbox(float(body.get('wait') or 0)))
            if self.path == '/api/ghresolve':
                try: return self.send(200, {'resolved': gh_resolve(int(body['rootCommentId']), bool(body.get('resolve')))})
                except Exception as e:
                    log('github resolve failed', body.get('rootCommentId'), e)
                    return self.send(502, {'error': str(e)[:300], 'code': 'github_failed'})
            if self.path == '/api/ghreact':
                try: return self.send(200, gh_react(body.get('kind'), int(body['id']), body.get('content'), bool(body.get('on'))))
                except Exception as e:
                    log('github reaction failed', body.get('kind'), body.get('id'), e)
                    return self.send(502, {'error': str(e)[:300], 'code': 'github_failed'})
            if self.path == '/api/claude':
                return self.send(200, {'threadId': route(body.get('threadId'), body.get('text') or '')})
        except Exception as e:
            return self.send(400, {'error': str(e)[:300], 'code': 'bad_request'})
        self.send(404, {'error': 'not found'})

def bind():
    for port in ([int(PORT_OPT)] if PORT_OPT else range(8765, 8800)):
        try: return ThreadingHTTPServer(('127.0.0.1', port), H), port
        except OSError:
            if PORT_OPT: raise
    sys.exit('no free port between 8765 and 8799')

if __name__ == '__main__':
    try: seen, was = json.load(open(os.path.join(STATE, 'ghsync.json'))).get('head'), json.load(open(os.path.join(STATE, 'diff.json')))
    except (OSError, ValueError): seen, was = None, []
    build()
    # A head that moved while no server ran is handled like one seen moving; docs left on unknown commits move either way.
    if seen and seen != REVIEW['reviewVersion']: enqueue(lambda: head_moved(seen, was))
    else: enqueue(lambda: reanchor(was))
    enqueue(fix_compare_links)
    srv, port = bind()
    for t in (watch_head, watch_app, worker): threading.Thread(target=t, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    url = f'http://127.0.0.1:{port}/'
    info = {'url': url, 'port': port, 'pid': os.getpid(), 'state': STATE, 'inbox': INBOX, 'login': LOGIN, 'fork': FORK, 'mine': REVIEW['data']['mine']}
    tmp = INFO + '.tmp'; json.dump(info, open(tmp, 'w')); os.replace(tmp, INFO)
    print(json.dumps(info), flush=True); log('listening on', url)
    if '--open' in argv: open_tab(url)
    srv.serve_forever()
