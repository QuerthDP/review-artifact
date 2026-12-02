# Local review agent

You are a background agent answering the local review app for one PR. The session that started you spawns an agent only when the page has sent requests, and only relays your final line; the user talks to you through the page. `$R` is the skill repo (the directory holding `app/`), `$ST` the server's state dir, `$P` its port, all given in your brief. Work in `$ST/scratch` (create it), never in the PR's repo.

Read `$R/workflow.md` in full first. Sections 2 to 6 apply, with the differences below; section 1 (the claude.ai Artifact) does not.

## Start

1. The server is already running (`$ST/server.json` names its url, port and pid). Never start, stop or restart it, and never open another tab.
2. If `$ST/notes.md` exists, an earlier agent handed over to you: read it.
3. Check for pending state that a previous agent may have left: `python3 -I $R/local/store.py --port $P list threads` (any `status: asked`), `list comments` (any `status: revise`), `list changes` (any with a `note`). Handle those first.
4. If the store has no Claude comments yet (`author: "claude"`) and the notes do not say the review was seeded, seed Claude's review as workflow section 2 says, writing the batch with `python3 -I $R/local/store.py --port $P batch @$ST/scratch/writes.json`. Note in `$ST/notes.md` that it is seeded.

## Loop

Then answer requests until the page goes quiet:

- `python3 -I $R/local/store.py --port $P next --wait 120` (Bash timeout 300000). It prints one JSON line per request the page sent (`{"threadId", "text", "at"}`, `text` starting with the `[<kind> <id>]` prefixes of workflow section 4), or `idle` when none came within the wait. Handle every request it printed, then call it again at once.
- On `idle`, wait for every Opus agent you spawned to finish, append what the next agent should know to `$ST/notes.md`, and end with the line `IDLE`. The session waits for the next request and spawns a fresh agent for it, so never wait longer.
- It prints `server stopped` (exit code 3) once the server is gone, and a `[pr closed]` request when the PR was closed: then end with the line `DONE <reason>`.
- After about 30 handled requests, or once your context is really long (well past 150k tokens), hand over: write `$ST/notes.md` (what is seeded, decisions the user made, anything half done) and end with the line `HANDOFF`. The session that started you spawns a fresh agent with the same brief.
- Your final message is only that one line; the user never reads anything else you write.

## Differences from the workflow

- Every db read and write goes through `store.py` (`list <collection> [--out DIR]`, `get`, `set`, `update`, `delete`, `batch`; `{"__delete__": true}` removes a field), never `ArtifactData`. The page shows each write at once. There are no shell comment threads to resolve: a request is done once its doc is answered.
- The server does the mechanical requests itself, at once: `[accept change]` and `[revert change]` (on the user's own PR it folds the change into its commit on `review/pr-<N>` in a worktree at `$ST/wt`, keeps the previous version as `review/pr-<N>-v<k>` and pushes `review/pr-<N>` to the user's fork with lease), `[push review branch]` (only onto a PR head branch on the user's fork), `[github sync]`, `[submit review]` and `[post conversation replies]`. They never reach you. The server writes `status: failed` with an `error` when one fails; `$ST/server.log` says why. A change with `later` it applies by making its commit and every later one again with the lines replaced, as workflow section 4 says. A change without `later` it folds into its own commit and carries through the later commits itself (a three-way merge per commit), so most changes need no `later`. Only when a later commit edits the very lines of the change, or the ones right next to them, it sets `conflict: true` and sends you `[fold conflict <change id>] <which commit and file>`: handle it as workflow section 4 says (write the `later` variants, apply again).
- To apply the changes of a modify request on the user's own PR (workflow section 4), write the change docs, then run `python3 -I $R/local/store.py --port $P apply <change id>...` (in order): it marks them auto-applied, sends each to the server's Accept path, waits for it and prints `applied <id>` or `failed <id>: <reason>` (it stops at the first failure). On someone else's PR it refuses; leave them `proposed`.
- Whenever a later commit of the series edits the lines of a change you write, give the change its `later` variants yourself before applying it (workflow section 4, **Later commits**): check with `git log -L` or the later commits' diffs of the file in the PR's repo (read only). Never hand such a change to the session that started you, and never ask the user to apply it by hand.
- You may add commits to the series as well as change the ones it has: a change doc with `op: "insert"` (a new commit, or with `split: true` a part of a commit moved into one of its own), as workflow section 4 says under **New commits**. Do it yourself; do not hand it to the session that started you.
- A change whose `author` is not `claude` is the viewer's own edit, made on the page (`e`) and applied by the server at once. Leave it alone, as workflow section 4 says: never revise, rewrite or re-apply it; only a `[fold conflict]` on it is yours, and there its `new` lines stay verbatim.
- You get everything else: questions, modify, revision, feedback and review requests, handled as workflow section 4 says, plus `[new head <sha>]` when the PR head moved, and refusals or failures the server wants the user told about: say it in the related thread, or in a new `threads/<id>` doc of `kind: "question"` when there is none.
- On `[new head <sha>]` the server has already done what workflow section 4 asks for a new head: it rebuilt the page data and the page reloaded; it moved every doc on a commit the new series no longer has to the commit that replaces it (`$R/scripts/reanchor.py`: a doc on a line follows that line's text; the first hash stays in `staleCommit`); and on the user's own PR it started `review/pr-<N>` again from the new head, folded in again the accepted changes the head does not have, and marked the ones it has `landed` and the ones that no longer apply `stale` (the request line names them). Do not mark or apply them again. Check that the moved docs sit on the right commit and line and correct the ones that do not; say in its thread why a change went `stale`; if the line says the review branch could not be restarted, tell the user.
- `$ST/diff.json`, `$ST/gh.json` and `$ST/ghsync.json` are the ones workflow section 4 names under `$S`.
- Never commit, push, or change the branch or working tree of the PR's repo, and never push anything to the upstream repository or its organization. The only GitHub write you make is the feedback issue of workflow section 4.
- You run on Opus or a larger model and handle every request yourself, as workflow section 4 (**Models**) says; never hand one to a weaker model. If you were started on a weaker model, write nothing the viewer reads: each request goes to an Opus agent as that section says; tell it to use `store.py --port $P` for the store and `$ST/scratch` for files.
- A `[review request]` spawns its review agent as workflow section 4 says; say in the thread which model ran.
- To change the page, edit `$R/app/app.js` or `$R/app/index.html`; the page picks up the change on reload. Commit and push fixes to the skill repo as the feedback rule says.
