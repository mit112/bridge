# Bridge — Architecture

Bridge is a locally hosted control panel for Claude Code work. It reads the state
of every project you drive from Claude Code — session history, git status, token
burn — stores the next-session prompt for each one, and launches a new session
from that prompt. It observes and launches sessions; it does not host them.

This document is for contributors. For usage, see the [README](../README.md).

## Design in one paragraph

One local server process is the **sole writer** to a SQLite database in WAL mode.
Everything else — the web UI, the `bridge` CLI, the Claude sessions that report
into it — is a client. Funnelling every write through one process gives zero lock
contention and no torn state under concurrent multi-session access, and keeps the
CLI stateless. The commands that could break that — `bridge index`, which used
to open its own `Store` — now POSTs `/api/refresh` to a panel answering on the
configured port and only touches the database when the connection is *refused*,
and `bridge backfill` refuses outright while a panel answers (there is no
backfill endpoint to delegate to), so running either beside `serve` still
leaves exactly one writer. `serve` itself takes a flock beside its database
before opening the `Store`, so a second panel — on any port — is refused
before the boot reconcile can journal a flip of the first panel's in-flight
rows. Most of
the database — sessions, git state, token counts — is a
pure derived cache of the transcripts on disk and can be deleted and rebuilt at
any time. Handoffs and scheduled runs are the exception: they are **authored**
data with no transcript to rebuild them from, so each is backed by its own
append-only on-disk journal (see Durability below) rather than the transcript
corpus.

```
  Claude session ─┐
  Claude session ─┼─► bridge CLI ──HTTP──┐
  /handoff cmd   ─┘                      │
                                         ▼
   ~/.claude/projects/*.jsonl ──►  ┌────────────┐
   git repos (read-only)     ──►   │   server   │──► SQLite (WAL)
   ~/.claude/sessions/*.json ──►   │  (FastAPI) │
   session-meta/*.json (opt) ──►   └─────┬──────┘
                                         │ HTML + SSE
                                         ▼
                                    web UI (browser)
                                         │ launch
                                         ▼
                              osascript → Terminal  |  claude --bg
```

## Stack

FastAPI + Jinja2 + Server-Sent Events, plain CSS and hand-written JavaScript. No
build step, no `node_modules`, no frontend framework. Python pinned via `uv`.
Runtime deps are `fastapi`, `uvicorn`, and `jinja2`; the CLI talks to the server
over stdlib `urllib`, not a dependency; `sqlite3` is from the stdlib. Server
binds to `127.0.0.1` and is gated by a loopback token (see *Authentication*
below) — it is a single-user local tool, and LAN exposure is deliberately out
of scope (a session-launcher must not be reachable off the loopback at all).

The API boundary between server and UI is clean, so the frontend is a contained
piece: server-rendered Jinja fragments, swapped into a persistent shell by a
small client-side router (no HTMX, no build step) and kept live by SSE plus an
in-place DOM morph.

## Data sources

| Source | Use | Trust |
|---|---|---|
| `~/.claude/projects/**/*.jsonl` | Sessions, titles, prompts, model, effort, branch, token usage | Authoritative |
| Project git repos | Branch, dirty count, ahead/behind, last commit, uncommitted age | Authoritative, read-only |
| `~/.claude/sessions/*.json` | Currently running sessions | Authoritative, may fail |
| `~/.claude/usage-data/session-meta/*.json` | Enrichment (tool counts, languages, commits, duration) | Optional, incomplete |

Every source is treated as untrusted input. Unknown record shapes and absent keys
are tolerated, never fatal: the corpus spans many months and many CLI versions.

## Modules

Each unit has one job, a typed interface, and independent tests.

- **`transcripts`** — JSONL → typed `SessionRecord`. Pure functions over paths,
  stdlib only. This is the one real engineering problem (see below).
- **`models`** — the typed dataclasses the pipeline carries between modules
  (`SessionRecord`, `GitState`, `Handoff`, `Launch`, `ScheduledRun`, `Card`),
  so no module re-invents a row shape.
- **`indexer`** — orchestrates incremental scans and upserts into the store,
  mapping moved project paths to a canonical path so split history merges.
- **`gitprobe`** — repo path → branch, dirty count, ahead/behind, last commit, and
  `oldest_uncommitted_at`. Shells out to `git` with a timeout; never mutates.
- **`agents`** — reads the `~/.claude/sessions/*.json` registry directly (no
  subprocess); returns *unavailable* on any read or shape failure.
- **`store`** — the SQLite schema and queries; the sole writer. WAL,
  `foreign_keys=ON`, `busy_timeout`. Migrations are additive only.
- **`registry`** — discovers and classifies projects (opt-out, not opt-in), then
  auto-hides known-noise transcript directories. Archives, never deletes.
- **`api`** — the app factory. Owns the collaborators every route closes over
  (store, config, injected launcher, notifier), hosts the middlewares, the SSE
  stream, and the page routes, and mounts the routers below. Starlette runs
  middleware in reverse declaration order, so the *last* one registered is the
  outermost and sees a request first.
- **`schemas`** — the Pydantic request bodies and the status vocabularies. Kept
  out of `api` so a router can import the model it validates without importing
  the module that mounts it; inline, every route split would be a cycle.
- **`routes_handoffs` / `routes_schedule`** — the write surfaces, as
  `build_router(*, store, cfg, launch_fn, notify)` factories rather than
  module-level routers, because each handler needs what `api` owns. Capture and
  launch share a module: `POST /api/launch` is the only consumer of a handoff.
- **`firing`** — the shared tail from an already-chosen prompt to a spawned
  session. `POST /api/launch`, `run-now`, and `scheduler.tick` all end here, so
  the scheduler needs it without needing a FastAPI app.
- **`diagnostics`** — what the diagnostics surface reports and what counts as
  degraded. Only `collect` needs the app's collaborators; the rest is pure.
- **`http_policy`** — policy about a *request* rather than about Bridge's data:
  static-asset caching, the fragment header the shell swaps on, and the host
  check that keeps a loopback-bound panel unreachable from elsewhere.
- **`filters`** — the Jinja filters and globals every render surface shares, so
  a caller that only formats a value never imports the route module.
- **`launcher`** — `(project, prompt, model, effort, mode)` → a spawned session.
- **`cli`** — the `bridge` CLI: a thin, stateless HTTP client.
- **`spool` / `schedspool`** — on-disk durability queues (see *Durability*).
- **`scheduler` / `schedule_view`** — scheduled sessions.
- **`notify` / `watcher`** — push-based liveness (see *Liveness*).
- **`hooks`** — the one state polling cannot see: a session sitting at a
  permission prompt. In-memory and expiring by design; JSONL stays the
  reconciliation source of truth.
- **`refresh`** — in-process refresh ownership: the gate that stops an
  explicit refresh and the periodic worker scanning from the same stale
  boundary at once. The periodic reindex is not the watcher's duplicate.
- **`drift`** — what moved in the repo between a handoff being written and
  being run (see *Drift* below). One comparison, shared by the card and the
  launch bytes, so they cannot disagree.
- **`backfill`** — one-time, LLM-free seed of history from existing transcripts.
- **`cards` / `dashboard` / `overview` / `projects_view` / `sessionmeta` /
  `settings_view` / `workspace`** — the server-rendered surfaces; `workspace`
  is the tabbed `/project/{id}` read model, built on `cards` so the two never
  diverge on git or liveness.
- **`config`** — `~/.bridge/config.toml`.
- **`__init__` / `__main__`** — the package spine: `__version__` from package
  metadata (no second copy to drift), one-time logging config, and the
  `bridge` entry point.
- **`_build`** — the commit-SHA sentinel: a plain committed module declaring
  `COMMIT_SHA = "unknown"`, overwritten only by the Homebrew formula at
  install time; git installs read the commit from `direct_url.json` instead.
- **`setup` / `update` / `diagnose`** — the install lifecycle: interactive
  first-run setup (config, LaunchAgent, handoff command) and the one pinned-SHA
  update primitive the CLI and panel button share; `diagnose` renders a
  read-only snapshot for a bug report — no database, no mutation, no network.
- **`auth`** — the panel token file (`~/.bridge/auth-token`, 0600 in a 0700
  directory, O_EXCL create-or-read), the signed session cookie derived from
  it (HMAC, so it survives restarts), the one-time bootstrap exchange
  credential, and the verify-then-send probe HMAC. A SEPARATE secret from
  `update`'s token; never rendered anywhere.

## The incremental indexer

A multi-gigabyte transcript corpus cannot be re-parsed on every refresh, so the
indexer persists `(path, size, mtime, parsed_offset, session_id)` per file and
re-parses only the byte range past `parsed_offset`.

- If a file's size shrank, treat it as rewritten and re-scan from offset zero.
- A truncated final line (a session still in flight) is expected, not an error:
  leave `parsed_offset` before it so the next scan picks it up.
- Parsing is streaming, line at a time; a whole file is never held in memory.
- A card needs only the first line plus the trailing lines; a full parse happens
  only on demand for the detail view.
- **Accepted limit:** a rewrite that lands at exactly the same size within one
  mtime tick is invisible to the scan, because `(size, mtime)` is the whole
  change signal. No content fingerprint is taken — transcripts are append-only in
  practice, so paying to hash every file would buy nothing.

The invariant that keeps this honest: **work done stays proportional to the delta,
not to the corpus size**, and there is a test that asserts exactly that.

## The gitprobe porcelain gotcha

Every failure mode here is the same one: a mangled path fails `stat()`, the file
drops out of the uncommitted-age computation while still counting in
`dirty_count`, and the staleness signal silently goes blind rather than erroring.

`git status --porcelain` encodes status in the first two columns, so an unstaged
modification is `` M path`` — a leading space. **Never strip the porcelain output
as a whole**: stripping shifts that line left and a fixed `line[3:]` slice then
mangles the path. Strip only where a scalar is wanted (branch, counts, log).

The text form is unparseable in general anyway, so the probe asks for
`--porcelain -z`. With git's default `core.quotepath=true` a non-ASCII path comes
back quoted and octal-escaped (`?? "caf\303\251.txt"`), and unquoting it needs a
full C-escape decoder, not `.strip('"')`. `-z` emits raw path bytes,
NUL-separated and never quoted, so non-ASCII paths, spaces and even newlines all
survive verbatim; stdout is decoded with `surrogateescape` so a path that is not
valid UTF-8 round-trips through `stat()` instead of raising. Records are split on
`\0` and each is `XY<space>path`. A rename or copy is **two consecutive records**
— new path first, then the origin — with no ` -> ` arrow; the origin record is
consumed by the parser, so it neither doubles `dirty_count` nor gets `stat()`ed
at a path that no longer exists.

## The store and additive migrations

SQLite has no `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, so replaying a schema
list on every open cannot add a column — the second open raises `duplicate column
name`. Column evolution therefore goes through a migration map plus an
`_ensure_columns()` step that consults `PRAGMA table_info` and issues `ALTER TABLE`
only for genuinely-absent columns; tables use `CREATE TABLE IF NOT EXISTS`. For the
derived tables, migrations only matter for preserving a *running* server's data,
never for correctness — a full rebuild reconstructs everything from transcripts.
`handoffs` and `scheduled_runs` are the exception: their rebuild source is their
own on-disk journal, not the transcript corpus, so losing both the database and
the journal loses them for good.

Core tables: `projects`, `sessions`, `handoffs`, `launches`, `scheduled_runs`,
`scan_state`, `git_cache`, plus a path-alias table that folds moved projects into
one canonical identity. `handoffs` and `scheduled_runs` are the authored tables
called out above — the migration story is the same, but a rebuild after data
loss for them means replaying their own journal, not re-scanning transcripts.

## The handoff loop

1. A session ends by asking Claude for a prompt to open the next session.
2. The `/handoff` slash command writes `{project, session_id, summary,
   next_prompt, suggested_effort}` to Bridge. There is no `suggested_model`:
   the command has no reliable way to read the running model, so it sends
   none, and `--model` stays available for a caller that does know.
3. The prompt now lives in one place, attached to its project and linked to the
   session that produced it. The project card shows it.
4. The card launches it. The prompt is **editable in the panel before launch** —
   tweaking before starting is the normal case.
5. The launcher pre-assigns the session UUID and writes a `launches` row *before*
   spawning, so a session is correlatable even if the spawn fails. On the next
   scan the indexer links the launch to its transcript, closing the loop:
   queued prompt → running session → completed session → next handoff.
6. That next session asks `GET /api/origin` which handoff it came from — the
   `launches` row from step 5 is the only thing that knows — and records the
   answer on the handoff it writes, as `parent_handoff_id` + `parent_outcome`.
   Both live on the **child**: a thread then needs no cross-row write and no
   second journal record type, and the verdict sits on the record of the session
   actually making the claim.

There is deliberately **no Stop hook** for automatic capture: it would fire on
every stop regardless of whether the session reached a meaningful boundary, and
fill the store with junk. Capture is an explicit act.

### Three launch modes, two vocabularies

`terminal` opens a new Terminal window via `osascript`; `background` runs
`claude --bg`; `exec` spawns **nothing** — it records the launch and returns
argv, which `bridge resume` then `execv`s in the terminal the caller is already
sitting in. The panel stays the single authority on how a session is
constructed even though it is not the process that starts one.

`launcher.MODES` therefore differs from `launcher.SCHEDULABLE_MODES`. A
*scheduled* `exec` run would consume its handoff and record a `started` launch
for a session running nowhere, because at the scheduled moment the caller that
would exec it is long gone.

### Drift

A handoff states a branch and a commit as fact, and both were true when it was
written. The CLI stamps the branch/HEAD/dirty/ahead it observed at capture —
client-side, because a handoff routinely spools while the panel is down and
drains hours later, so a server-side probe would record the repo as it was at
*ingest*. `drift.compare` reads that fingerprint against the git state the card
build already probed (no subprocess of its own), and the same sentence is both
rendered on the card and prepended to the bytes a drifted launch runs.

Absence is never read as stillness: a handoff captured before the fingerprint
existed, one from a directory that is not a repo, and one whose repo the panel
cannot currently read all produce no drift rather than an empty one.

## Durability

A handoff must never be lost. If the server is unreachable when the CLI writes
one, the CLI writes it to an on-disk spool (`~/.bridge/spool/`) and exits zero — a
session must never fail because the panel is down — and the server drains the
spool on next boot. Scheduled sessions have the same guarantee via a second spool,
with claims journaled so a run-now can't double-fire.

Both journals are replayed into an empty table on every `serve` boot, before
that drain — a replay only ever runs into an empty table, so a drain first would
shut it out — and by a standalone `bridge index`. A `bridge index` that defers
to a running panel only reindexes, so after `rm ~/.bridge/bridge.db` it is the
panel's restart that brings handoffs and schedules back.

## Liveness

Every surface stays live without a manual refresh:

- The server pushes SSE events; the browser morphs the affected fragment in place
  rather than reloading, so scroll position and focus survive.
- Freshness is push-based: a notifier fans out changes to connected clients, and a
  filesystem watcher over the transcript directory turns a new transcript line
  into a sub-second update. An active-surface polling cadence backs it up.
- The watcher's cost scales with the **change**, not the corpus. Stat-ing every
  `*.jsonl` twice a second cost 11.9% of a core over 21h of an idle panel, so each
  poll now stats only two cheap tiers: every *directory's* mtime, which is what a
  created or deleted transcript moves, re-listing just the directories that
  changed (and any recently-touched one, since a coarse 1s directory mtime can
  otherwise hide a file created in the same tick); and the *hot set*, the files
  touched within the last five minutes, which is the only set an active session
  can be appending to. Neither tier can see a cold file rewritten in place, so the
  whole tree is re-walked and reconciled every 15s — the same cadence as the
  reindex tick. A detected change then waits for a quiet lull before firing once,
  coalescing a burst of writes into one reindex.
- The watcher watches only what the indexer reads. `registry.transcript_files`
  globs exactly one level under the transcripts root and skips noise
  directories; the watcher walked the whole subtree, so the nested
  `<session>/subagents/` transcripts — the most write-active part of a real
  corpus — each fired a full reindex that by construction could find nothing.
  A panel with no client open was reindexing about 1.4 times a second, every
  run scanning zero files. `indexer.indexed_dirs` is the shared predicate that
  keeps the two scopes identical, and a test pins them together: widening one
  without the other silently reintroduces the no-op storm.
- Measured end to end on a real corpus (11,392 transcripts, one directory
  holding 74% of them), those two changes took an idle panel from 9.1% of a
  core to 2.2%; one connected client adds roughly two points. The remaining
  cost is that a reindex still re-examines the whole corpus rather than the
  files the watcher already knows changed.
- Navigation uses a persistent shell (no full-page reload between routes); route
  bodies are swapped into a single scroll container.

## Authentication

The panel spawns sessions — including with `permission_mode:
bypassPermissions` — so it is a code-executing loopback tool, not a dashboard.
Layer 1 (loopback bind + Host pin `api._loopback_host_only` + Origin check
`api._same_origin_writes_only`) stops browsers from other origins but not
another OS user, a sandboxed app with egress, or a port-squatter impersonating
the panel to `bridge resume`. Layer 2 is a file token, checked by an inner
middleware (`api._require_auth`, declared first so it runs last — layer-1
refusals keep their shape):

- **`~/.bridge/auth-token`** — `secrets.token_urlsafe(32)`, created O_EXCL
  0600 in a 0700 directory, chmod'd on every load. A separate secret from
  `update`'s token (which owns only `/api/update`, bounded by the pinned-SHA
  and Sec-Fetch-Site legs); the auth token is never rendered into any page,
  meta tag, or JS global. (The old scrapable `<meta name="bridge-update-token">`
  is deleted: serving a bearer from an unauthenticated page proves nothing.)
- **Bootstrap** — `bridge auth-url` prints `http://127.0.0.1:<port>/bootstrap#<token>`.
  The token rides the URL **fragment**, which browsers never send to the
  server, so it cannot land in uvicorn's access log (a `?token=` query would
  be logged verbatim) or a Referer header. The standalone bootstrap page
  exchanges it for a signed, 120-second, single-use credential
  (`auth.exchange_credential`, consumed atomically under a lock); POSTing
  that mints the cookie and redirects to `/`. Garbage tokens mint nothing.
- **Cookie** — `bridge_session`, an HMAC of the file token (never the token
  itself, never per-process state, so it survives restarts and self-update
  reinstalls): `HttpOnly; Path=/; SameSite=Lax; Max-Age=one year`. Lax rather
  than Strict so mail/chat click-through works; the residual is covered by
  the Origin check on writes. No `Secure` (plain-http loopback). Hosts are
  canonicalised: any accepted loopback hostname (`localhost`, `[::1]`)
  redirects its bootstrap onto `127.0.0.1`, where the cookie is minted.
- **Gate** — every route except `/bootstrap`, `/api/auth-probe`, and
  `/api/hooks` requires the cookie or `Authorization: Bearer <auth token>`
  (`secrets.compare_digest`, constant-time). Unauthenticated HTML gets a
  minimal sign-in page (which never prints the token and names
  `bridge auth-url`); `/api/*` and `/events` get 401 JSON. `/events`
  authenticates by cookie — `EventSource` cannot send headers, which is why
  the cookie form exists beside the header form. `/api/update` dual-accepts
  at the gate (its bearer is the UPDATE token) and the route's own leg then
  decides: update bearer OR session cookie may authorize; the auth bearer
  alone may not, so the two secrets are never conflated.
- **Verify-then-send** — before any CLI call sends the long-lived bearer,
  `cli._verify_panel` POSTs a fresh nonce to `/api/auth-probe` and
  constant-time-verifies the panel's `HMAC(token, nonce)`. A squatter on the
  port who does not hold the token file cannot forge it, so the bearer is
  never harvested unverified. Failure semantics per command contract:
  `handoff` spools (unreachable-equivalent, exit 0); `launch`/`resume` fail
  loud (exit 1) before claiming anything. The inventoried probes
  (`bridge index`'s `/api/refresh`, setup's `/api/diagnostics`) run the same
  funnel via `__main__._verified_panel_headers`.
- **401/403 spool carve-out** — `bridge handoff` routes payload refusals
  (422) to `rejected/` (never drained, poison-pill rationale), but an auth
  refusal (401/403) spools for retry instead: it means "this install's token
  file and the panel disagree", not "this payload is bad", and the boot
  drain ingests spooled handoffs with no HTTP at all. **Deploy discipline:
  install the fixed CLI before enabling panel auth — never panel-first.**
- **`/api/hooks` exemption** — Claude Code's http-hook dispatcher CAN send a
  header, but the handler contract is "always answer 200" and needs_input
  has no other source: a 401 would silently drop the waiting-on-human signal
  if a settings migration missed. Residual risk is a forged 10-minute
  in-memory overlay that nothing persists or launches from and the liveness
  sensor reconciles away. The emitted hook shape stays headerless; hook
  detection (type+url) remains correct either way. If header auth is ever
  adopted here, the `$VAR` credential-guard in the dispatcher is the
  unverified residual to pin down first.
- **Limits, honestly** — a same-uid squatter wins (it reads the 0600 file
  directly); that was true before and nothing is lost. The probe closes the
  other-uid/accidental window, the only one where at-rest 0600 buys anything.
  TLS is disproportionate for single-user loopback (no CA to trust, no
  hostname to verify); per-request signing is likewise disproportionate
  (the probe already proves the listener before each call).

## Launching a session

- **terminal**: `osascript` opens a new terminal running
  `claude --session-id <uuid> --model <m> --effort <e> --name "<title>" "<prompt>"`
  in the project directory.
- **background**: the same argv with `--bg`, no terminal.

The prompt is passed as a single argv element, never interpolated into a shell
string; prompts are multi-line untrusted text and the AppleScript payload is
escaped. If a launch fails, the UI surfaces the error *and* copies the prompt to
the clipboard, so the user is never stuck.

## Error handling

Every external input is untrusted and every probe may fail without taking down a
card. No probe failure may prevent the dashboard from rendering — a card with
several failed probes still renders with what it has.

| Failure | Behavior |
|---|---|
| Malformed JSONL line | Skip, increment `parse_errors`, surface count in diagnostics. Never abort a scan. |
| Truncated final line | Expected; leave `parsed_offset` before it. |
| Transcript file shrank | Treat as rewritten; re-scan from offset zero. |
| `git` timeout or non-repo | Mark git *unknown* on that card only; show last good cache with its age. |
| Registry read (`~/.claude/sessions/*.json`) fails | Live band renders *unavailable*; rest of card unaffected. |
| Server unreachable from CLI | Spool to disk, exit zero, drain on boot. |
| Launch fails | Surface the error in the UI and copy the prompt to the clipboard. |
| Project path no longer exists | Auto-archive, keep history. |

## Presentation principles

- Cards sort by **actionability**, not alphabetically: queued handoff → running
  now → dirty and stale → recently active → idle. The first question a card
  answers is *does this want me right now?*
- A **pinned project outranks every other card, a queued handoff included**, and
  that is deliberate: every other sort term is something Bridge inferred, while a
  pin is the one thing the user said outright, and an inference must not overrule
  an instruction — at the knowingly-accepted cost that the top card is no longer
  guaranteed to be the one with a next step ready.
- **Color carries meaning only.** One accent for *running*, one warning treatment
  for *risk*; everything else earns attention through weight and whitespace.
- **One number per concern, unit implied** (`47 dirty`, not
  `Uncommitted changes: 47 files`).
- The uncommitted-work-age warning is the highest-value element on the card and
  the only warning treatment. It appears when the oldest uncommitted change
  exceeds `stale_hours` (configurable), and never for a project with no tracked
  modifications.
- Token burn is reported as **absolute counts, never as a percentage of a limit**
  — the usage model is a rolling window with no published total, so a percentage
  would have no denominator.
- WCAG 2.2 AA is non-negotiable: sufficient contrast on every text/background pair,
  status never conveyed by color alone (glyphs carry it too), full keyboard
  operation, visible focus rings. Dark and light are both first-class, driven by
  `prefers-color-scheme`.

## Testing

pytest, and the suite is **hermetic** — it must pass under a clean `$HOME` with no
real transcript corpus present. A test that only passes because of the author's
own `~/.claude` data is a bug, not a pass. Highlights: hand-built fixture JSONL
covering compaction, sidechains, malformed and truncated lines, missing keys, and
file-shrank-since-last-scan; a perf test asserting incremental rescan work is
proportional to appended bytes; temp-repo git probes; a concurrent-writer test for
the WAL sole-writer assumption; a fake `claude` on `PATH` so the launcher tests
assert the exact argv without ever spawning a real session.
