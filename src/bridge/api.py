"""FastAPI application: the panel's routes, and the app factory that wires them.

This process is the sole writer and the sole spawner. The `bridge` CLI speaks
HTTP to it and never opens the database; the panel and the CLI are both thin
clients of `POST /api/launch`, and neither imports `launcher`.

The route groups themselves live in `routes_*` modules and are mounted here --
`create_app` owns the collaborators they close over (store, config, injected
launcher, notifier) and nothing else can hand those out.
"""

import asyncio
import json
import logging
import secrets
import threading
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from bridge import agents, auth, hooks, setup, spool, update
from bridge.cards import (
    FIVE_HOURS,
    GitProbeCache,
    LivenessDebouncer,
    build_cards,
)
from bridge.config import Config
from bridge.dashboard import DashboardBuilder
from bridge import diagnostics
from bridge.filters import register_template_filters
from bridge.firing import LaunchFn
from bridge.http_policy import (
    FRAGMENT_HEADER,
    LOOPBACK_HOSTNAMES,
    UNSAFE_METHODS,
    CachedStaticFiles,
    _hostname,
    _layout_for,
)
from bridge.models import AgentsState
from bridge.notify import ChangeNotifier
from bridge.overview import build_overview
from bridge.projects_view import build_projects
from bridge.refresh import RefreshCoordinator
from bridge.routes_handoffs import build_router as build_handoffs_router
from bridge.routes_schedule import build_router as build_schedule_router
from bridge.schedule_view import build_schedule
from bridge.schemas import ProjectPatch, UpdateIn
from bridge.settings_view import build_settings
from bridge.store import Store, now_epoch
from bridge.workspace import build_workspace

HERE = Path(__file__).parent

log = logging.getLogger(__name__)

# Standalone auth pages: inline-styled, no base.html (no update-token meta,
# no SSE), because a credential exchange must not ship shell chrome that
# talks to the panel before it is authenticated. The sign-in page never
# prints the token -- it names the recovery command instead.
_SIGNIN_BODY = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Bridge — sign in</title>
<style>body{font-family:system-ui,sans-serif;margin:4rem auto;max-width:34rem;padding:0 1rem;color:#1b1714;background:#f5efe3}code{background:#fff;border:1px solid #d8cfc0;border-radius:4px;padding:.1em .35em}</style>
</head><body>
<h1>Bridge needs authentication</h1>
<p>Run <code>bridge auth-url</code> in a terminal on this machine, then open
the URL it prints. It carries a one-time sign-in for this browser; after
that this page is never shown again until the cookie expires.</p>
</body></html>
"""

# The fragment script below is the whole exchange: the token arrives in the
# URL fragment (never sent over the wire, never in a query string uvicorn
# would log), the script POSTs it in the form BODY, and the POST handler
# swaps it for the cookie. The hidden `exchange` field is kept empty here --
# it exists for scripted clients presenting a signed credential instead. A
# browser with JS disabled gets the explanation, not a dead form.
_BOOTSTRAP_BODY = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Bridge — signing in</title>
<style>body{font-family:system-ui,sans-serif;margin:4rem auto;max-width:34rem;padding:0 1rem;color:#1b1714;background:#f5efe3}code{background:#fff;border:1px solid #d8cfc0;border-radius:4px;padding:.1em .35em}</style>
</head><body>
<h1>Signing you in…</h1>
<p id="status">Exchanging your one-time sign-in for a session cookie.</p>
<form id="exchange" method="post" action="/bootstrap" hidden>
<input type="hidden" name="exchange" value="">
<input type="hidden" name="token" value="">
</form>
<script>
(function () {
  // The fragment token (POSTed in the body, never logged) is the
  // presentation; the empty exchange field is the scripted-client fallback.
  var frag = (window.location.hash || "").replace(/^#/, "");
  if (frag) document.querySelector('input[name="token"]').value = frag;
  document.getElementById("exchange").submit();
})();
</script>
<noscript><p>JavaScript is required for the sign-in exchange. Re-run
<code>bridge auth-url</code> and open its URL in a browser with JavaScript
enabled.</p></noscript>
</body></html>
"""

# An idle SSE connection is an awaited future on the event loop, not a pinned
# threadpool worker, so the cap is no longer rationed against anyio's ~40
# shared thread tokens. What it still bounds is per-connection memory and the
# fan-out cost of one rebuild burst per change; 64 is well past any plausible
# number of open Bridge tabs on one machine.
MAX_SSE_CONNECTIONS = 64

def create_app(
    store: Store, cfg: Config, *, launch_fn: LaunchFn,
    refresh_coordinator: RefreshCoordinator | None = None,
    notifier: ChangeNotifier | None = None,
    update_checker: update.UpdateChecker | None = None,
    auth_token: str | None = None,
) -> FastAPI:
    app = FastAPI(title="Bridge")

    # Auth seam, defaulted exactly like `update_checker` below: production
    # reads the token FILE (`bridge.auth`), so a fresh install refuses with
    # zero configuration, while a test can pin a known value. Never a
    # per-process random -- the cookie is an HMAC of the file token, so it
    # survives restarts and self-update reinstalls alike.
    app.state.auth_token = (
        auth_token if auth_token is not None else auth.read_or_create_token()
    )
    app.state.exchange_set = auth.ExchangeSet()

    # --- loopback token auth (layer 2, inside layer 1) ----------------------
    #
    # Declared FIRST so it runs LAST (innermost): the Host pin and Origin
    # checks above stay outermost and their refusals keep the nosniff/fragment
    # headers rather than becoming a login page. Binding 127.0.0.1 plus those
    # two checks stops a browser page from another origin, but not another OS
    # user on this Mac, a sandboxed app with egress, or a port-squatter
    # impersonating the panel -- a token file only the owner can read (0600,
    # `bridge.auth`) closes that. The panel remains the authority on
    # `permission_mode: bypassPermissions` launches, so this gate is load-
    # bearing, not decoration.
    #
    # Exemptions are exactly two, listed inline so the residual risk is
    # auditable in one place:
    #   * `/bootstrap` (GET + POST) -- the exchange endpoint itself; without
    #     it there is no way to present the token at all.
    #   * `/api/auth-probe` -- the verify-then-send proof itself: it reveals
    #     only an HMAC of the caller's fresh nonce, which proves possession
    #     of the file token without disclosing it. Gating it would be
    #     circular (the client has sent nothing yet).
    #   * `/api/hooks` -- Claude Code's http-hook dispatcher CAN send a
    #     header (HttpHookSchema `headers`), but the handler contract is
    #     "always answer 200" (`hooks.HookState.record`): a 401 here would
    #     silently drop events, and needs_input has NO other source, so a
    #     missed settings migration would break the waiting-on-human signal
    #     permanently and invisibly. Exemption residual risk is a forged
    #     10-minute in-memory overlay that nothing persists or launches from
    #     and the liveness sensor reconciles away -- strictly smaller.
    # Everything else is gated, including `/static`: an unauthenticated
    # asset fetch proves nothing and costs nothing to refuse.
    _AUTH_EXEMPT = frozenset({"/bootstrap", "/api/hooks", "/api/auth-probe"})

    def _authenticated(request: Request) -> bool:
        """Cookie OR bearer, constant-time, against the FILE token.

        On `/api/update` the Authorization bearer is the UPDATE token (a
        different secret, owned by the route's own leg below); the gate
        dual-accepts either token there so both clients pass the gate and
        the route decides -- the two secrets are never conflated into one.
        """
        token = request.app.state.auth_token
        # No caller-side emptiness pre-guards: `cookie_valid`/`token_valid`
        # are the single fail-closed point (None/"" -> False inside), so
        # their empty legs stay reachable -- and falsifiable -- from here.
        # `request.cookies.get` returns str|None and headers str, exactly
        # the functions' `str | None` contract, so no type guard is needed.
        cookie = request.cookies.get(auth.COOKIE_NAME)
        if auth.cookie_valid(cookie, token):
            return True
        header = request.headers.get("authorization", "")
        presented = header[7:] if header.lower().startswith("bearer ") else ""
        if auth.token_valid(presented, token):
            return True
        # `/api/update` is decided by the route's own leg (which answers the
        # documented 403 for a bad/missing UPDATE bearer): the gate admits
        # the attempt so that leg -- not the gate's 401 -- is what refuses.
        # The route then applies its dual rule (update bearer OR session
        # cookie; auth bearer alone never suffices).
        if request.url.path == "/api/update":
            return True
        return False

    @app.middleware("http")
    async def _require_auth(request: Request, call_next):
        if request.url.path in _AUTH_EXEMPT or _authenticated(request):
            return await call_next(request)
        # An HTML navigation gets the sign-in page (never the token);
        # anything under /api/ and the SSE stream gets JSON 401 -- SSE
        # carries the cookie automatically, which is exactly why the
        # cookie form exists beside the header form.
        if request.url.path.startswith("/api/") or request.url.path == "/events":
            return JSONResponse({"detail": "authentication required"},
                                status_code=401)
        return HTMLResponse(_SIGNIN_BODY, status_code=401)

    @app.middleware("http")
    async def _fragment_never_cacheable(request: Request, call_next):
        # A fragment and its full document share a URL, differing only by the
        # request header `_layout_for` reads. Left cacheable, a browser can
        # store the headless fragment under the page URL and then hand it back
        # as the whole document on a back/forward navigation -- the page renders
        # unstyled (no <head>, no app.css) until a manual reload. Chrome's memory
        # cache keys on URL alone and ignores `Vary`, so `no-store` -- not `Vary`
        # -- is what actually keeps the fragment from ever being reused as a
        # document; `Vary` still marks the dependency for well-behaved caches.
        response = await call_next(request)
        if FRAGMENT_HEADER in request.headers:
            response.headers["Cache-Control"] = "no-store"
            response.headers["Vary"] = "X-Bridge-Fragment"
        return response

    # Binding 127.0.0.1 does not decide which NAME the browser used to get here.
    # An attacker who points `evil.example` at 127.0.0.1 and gets the user to
    # open `http://evil.example:8787/` has a page the browser treats as
    # same-origin with the panel: `Origin` and `Host` both read
    # `evil.example:8787`, so the Origin check below sees them agree and allows
    # the write. That reaches `POST /api/launch` with
    # `permission_mode: bypassPermissions`, and every GET's body besides.
    #
    # Pinning `Host` to a loopback literal is what the Origin check cannot do
    # on its own: the attacker controls the name, but cannot make a browser
    # send `Host: 127.0.0.1` for a page served from their own domain. This runs
    # on reads too -- once the page is same-origin, the responses are readable.
    @app.middleware("http")
    async def _loopback_host_only(request: Request, call_next):
        host = request.headers.get("host")
        # No `Host` at all is refused too. It is the header this check exists to
        # read, so treating "absent" as "fine" made the guard optional to whoever
        # was attacking it -- HTTP/1.0 has no required Host, and a raw socket can
        # simply omit it. Every sibling check in this file fails closed; this one
        # failed open.
        if host is None or _hostname(host) not in LOOPBACK_HOSTNAMES:
            log.warning("refused non-loopback %s %s for host %r",
                        request.method, request.url.path, host)
            return JSONResponse({"detail": "non-loopback host refused"},
                                status_code=403)
        return await call_next(request)

    # Binding 127.0.0.1 keeps another machine out; it does NOT keep out a page
    # already in this machine's browser. A cross-origin `<form method=post>`
    # aimed at http://localhost:8787/api/refresh is a same-machine request, and
    # the body-less POSTs (`/api/refresh`, schedule `run-now`, schedule
    # `retry`) need no readable response to have already done their work --
    # they are exactly the shape a form post can reach.
    #
    # An Origin check is the entire fix. A browser sets the header on every
    # unsafe cross-origin request and a page cannot suppress it, while the CLI
    # and Claude Code's hook dispatcher are server-side HTTP clients that send
    # none at all -- so "absent" stays allowed and nothing off-browser changes.
    @app.middleware("http")
    async def _same_origin_writes_only(request: Request, call_next):
        origin = request.headers.get("origin")
        if (request.method in UNSAFE_METHODS and origin is not None
                and urlsplit(origin).netloc != request.headers.get("host")):
            log.warning("refused cross-origin %s %s from %r",
                        request.method, request.url.path, origin)
            return JSONResponse({"detail": "cross-origin write refused"},
                                status_code=403)
        response = await call_next(request)
        # Nothing here should ever be sniffed into another type. Bridge renders
        # user-controlled text (launch prompts, transcript excerpts, project
        # paths) and answers errors as JSON; a body reinterpreted as HTML is
        # the ordinary way either of those becomes script.
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    if refresh_coordinator is None:
        refresh_coordinator = RefreshCoordinator(store, cfg)
    app.state.refresh_coordinator = refresh_coordinator

    if notifier is None:
        notifier = ChangeNotifier()
    app.state.notifier = notifier

    if update_checker is None:
        # A disabled checker never touches the network, so route tests and a
        # panel built directly both get a valid `update` object for free.
        update_checker = update.UpdateChecker(enabled=cfg.update_check_enabled)
    app.state.update_checker = update_checker

    # Drain before serving. Under the manual-`bridge serve` uptime model this is
    # the main way handoffs arrive, so it runs on every boot.
    #
    # `OSError` and not `Exception`: an unreadable or missing spool must not stop
    # the panel, but a *programming* error in the drain must not be swallowed
    # either. A catch-all here silently absorbed a test guard, and would just as
    # silently leave handoffs accumulating in the spool while cards showed none.
    try:
        app.state.boot_drain = asdict(spool.drain(store, cfg.spool_dir))
    except OSError as exc:
        log.warning("boot drain failed: %s", exc)
        app.state.boot_drain = {"error": repr(exc)}
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    register_template_filters(templates.env)

    # The sidebar's connection/freshness readout is shell chrome -- every page
    # renders it, but only Overview builds the full dashboard model that carries
    # `freshness`. This computes the SAME `{server, index_at, index_age_seconds}`
    # projection the dashboard envelope does (bridge.dashboard._envelope), cheaply
    # and lazily at render time, so base.html's default `shell_status` block can
    # show it on Projects/Schedule/Settings/Diagnostics without each route
    # threading the value through its own context.
    def _shell_freshness() -> dict:
        now = int(time.time())
        status = refresh_coordinator.status_snapshot()
        index_at = status.index_at
        if index_at is None:
            latest = store.latest_index_run()
            if latest is not None:
                index_at = int(latest["ran_at"])
        age = max(0, now - index_at) if index_at is not None else None
        return {
            "server": "unavailable" if status.server == "unavailable" else "available",
            "index_at": index_at,
            "index_age_seconds": age,
        }

    templates.env.globals["shell_freshness"] = _shell_freshness
    # No `update_token` global: the auth packet deleted the scrapable meta
    # tag, because serving a bearer from a page proves nothing (anyone who
    # can load the page can read it). The update button rides the session
    # cookie; the endpoint's own leg still accepts the update token itself
    # for the CLI path. `filters.register_template_filters` stubs the global
    # to "" for bare-env renders.

    @app.exception_handler(StarletteHTTPException)
    async def _not_found(request: Request, exc: StarletteHTTPException):
        """A page URL gets a page; everything under `/api/` keeps its JSON.

        Split on the path, not on `Accept`: `/project/{id}` is an HTML route
        whichever client asked, and the JSON branch's `{"detail": ...}` shape
        is a contract the CLI and the panel's own fetches parse. Scoped to 404
        because that is the only status an HTML route raises -- anything else
        arriving here is unexpected and should keep the framework's own
        handling rather than be dressed up as a missing page.
        """
        if exc.status_code == 404 and not request.url.path.startswith("/api/"):
            return templates.TemplateResponse(
                request, "404.html",
                {"active": None, "path": request.url.path},
                status_code=404,
            )
        return await http_exception_handler(request, exc)

    app.mount("/static", CachedStaticFiles(directory=str(HERE / "static")), name="static")

    # One debouncer for the whole app, because the busy -> idle hold is state
    # ACROSS requests: a per-request instance would have nothing to remember
    # and the hysteresis would never fire.
    debouncer = LivenessDebouncer()

    # One git probe cache, for the same reason: a freshness window and a set of
    # in-flight refreshes are both cross-request state, and a per-request
    # instance would be cold on every page load -- which is the situation it
    # exists to end.
    git_cache = GitProbeCache(store)

    # --- hooks --------------------------------------------------------------
    #
    # The receiving end of `Notification` / `SessionStart` / `SessionEnd`,
    # posted by Claude Code as `type: "http"` hooks. This route is the ONLY
    # route to a `needs_input` state: no JSONL entry records a permission
    # prompt, so polling and transcript-tailing provably cannot see one.
    #
    # It must always answer, always fast, and never with an error. A hook that
    # fails is noise in somebody's unrelated session, and one that hangs stalls
    # a turn -- which is why the settings entries carry an explicit `timeout`
    # and why nothing below can raise.

    # --- auth bootstrap -------------------------------------------------------
    #
    # `bridge auth-url` prints a URL carrying the token in its FRAGMENT --
    # browsers never send fragments to the server, so the token cannot land
    # in access logs or Referer headers. There is deliberately NO `?token=`
    # query presentation (B2): uvicorn logs the full query string to
    # serve.log, which would persist the token in a world-readable log the
    # moment anyone bootstrapped. The inline script below reads the fragment
    # and POSTs it in the BODY (never logged) -- or, for scripted clients, a
    # signed, short-lived, single-use exchange credential minted server-side
    # -- either way the POST below is the only decision point. This page is
    # STANDALONE (no base.html): no update-token meta, no SSE wiring, no
    # always-connecting shell chrome alongside a credential exchange.

    @app.get("/bootstrap")
    def bootstrap_page(request: Request):
        # Served UNCONDITIONALLY (it prints no secret): a fragment token
        # never reaches the server on GET -- that is the point of the
        # fragment -- so the page must render for the script to run at all.
        # Canonicalisation onto 127.0.0.1 still applies: the panel accepts
        # localhost/[::1] too, but a cookie minted for one host does not ride
        # to another, so a non-127.0.0.1 host redirects to the canonical one
        # (the script re-reads `location.hash` after landing).
        host = request.headers.get("host", "")
        hostname = _hostname(host)
        port = host.rpartition(":")[2] if ":" in host else ""
        if hostname != "127.0.0.1":
            target_port = f":{port}" if port else ""
            return RedirectResponse(
                f"http://127.0.0.1{target_port}/bootstrap", status_code=303)
        return HTMLResponse(_BOOTSTRAP_BODY)

    @app.post("/bootstrap")
    async def bootstrap_exchange(request: Request):
        # Parsed by hand rather than `request.form()`: the panel deliberately
        # ships no `python-multipart`, and one field needs no parser library.
        # Two presentations, one decision:
        #   * `token=<fragment token>` -- the browser flow: the inline script
        #     reads `location.hash` and POSTs it in the body. The body is
        #     never written to the access log (uvicorn logs the URL line
        #     only), which is the entire reason the token travels in a
        #     fragment and then a body, never a query string.
        #   * `exchange=<signed credential>` -- for scripted clients that
        #     already hold a signed credential (single-use, 120s TTL; see
        #     `auth.exchange_valid` / `ExchangeSet`).
        from urllib.parse import parse_qs

        raw = (await request.body()).decode("utf-8", "replace")
        values = parse_qs(raw, keep_blank_values=True)
        presented = (values.get("exchange") or [""])[0]
        # A `token` field PRESENT (even empty -- the script always submits
        # it) is a fragment presentation and goes through `token_valid`,
        # whose empty leg is the fail-closed point. Only a POST with NO
        # token field at all is the signed-credential presentation.
        if "token" in values:
            fragment_token = (values.get("token") or [""])[0]
            if not auth.token_valid(fragment_token, request.app.state.auth_token):
                log.warning("refused bootstrap exchange: bad fragment token")
                return JSONResponse({"detail": "bad bootstrap token"},
                                    status_code=403)
        elif not auth.exchange_valid(presented, request.app.state.auth_token):
            log.warning("refused bootstrap exchange: bad exchange credential")
            return JSONResponse({"detail": "bad bootstrap exchange"},
                                status_code=403)
        elif not request.app.state.exchange_set.consume(presented):
            log.warning("refused bootstrap exchange: credential already used")
            return JSONResponse({"detail": "bootstrap exchange already used"},
                                status_code=403)
        response = RedirectResponse("/", status_code=303)
        # Lax, not Strict: Strict would break click-through from mail/chat
        # links (the residual is covered by the Origin check on writes, and
        # the cookie is HttpOnly so script cannot read it either way). No
        # Secure attribute: the panel is plain-http loopback, and a Secure
        # cookie on an http URL would be dropped by some clients.
        response.set_cookie(
            auth.COOKIE_NAME, auth.cookie_value(request.app.state.auth_token),
            path="/", httponly=True, samesite="lax",
            max_age=auth.COOKIE_MAX_AGE_S,
        )
        return response

    @app.post("/api/auth-probe")
    async def auth_probe(request: Request):
        """Proof of possession for verify-then-send clients.

        The client sends a fresh random nonce (no secret); the panel answers
        `HMAC-SHA256(token, nonce)` and the client constant-time-verifies it
        BEFORE sending the long-lived bearer anywhere. A squatter on the
        port who does not hold the token file cannot forge the answer, so
        the bearer is never harvested by an impostor. The response never
        contains the token -- the nonce is echoed only inside the HMAC.
        Exempt from the gate (see `_AUTH_EXEMPT`): it IS the pre-credential
        handshake.
        """
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - a malformed probe is just refused
            body = {}
        nonce = body.get("nonce") if isinstance(body, dict) else None
        if not isinstance(nonce, str) or not nonce:
            return JSONResponse({"detail": "nonce required"}, status_code=400)
        return {"hmac": auth.probe_hmac(request.app.state.auth_token, nonce)}

    hook_state = app.state.hook_state = hooks.HookState()
    dashboard_builder = app.state.dashboard_builder = DashboardBuilder(
        store,
        cfg,
        refresh_coordinator,
        debouncer=debouncer,
        hook_state=hook_state,
        agents_fn=lambda: agents.probe(),
        git_cache=git_cache,
        now_fn=now_epoch,
    )

    @app.post("/api/hooks")
    async def post_hook(request: Request):
        try:
            event = await request.json()
        except Exception:  # noqa: BLE001 - a malformed body is still a 200
            return {"ok": True}
        try:
            hook_state.record(event)
        except Exception:  # noqa: BLE001
            pass
        app.state.notifier.bump()
        return {"ok": True}

    # --- SSE ----------------------------------------------------------------
    #
    # Snapshot on connect, then deltas WITH tombstones, a named `refresh` when
    # the server wants the client to resync over REST, and a capped stream that
    # lets `EventSource` reconnect rather than running an unbounded generator.
    #
    # There is deliberately no `Last-Event-ID` handling. Every reconnect opens
    # with a full snapshot, so there is nothing to replay -- which also deletes
    # the "requested event older than the retained window" branch entirely.
    #
    # Session status NEVER depends on client connectivity. Gating poll *cadence*
    # on connected clients would be fine; deriving *state* from it is the bug
    # class that produced three separate reported failures elsewhere.

    SSE_MAX_SECONDS = 300.0
    REBUILD_FLOOR_S = 0.2      # min seconds between builds; caps probe cost under storms

    # Published on `app.state` so the cap's tests can wait on the real counter
    # reaching a known value instead of sleeping and hoping N client threads
    # got there. `TestClient` buffers a streaming response to completion before
    # it hands back a status line, so the counter is the only in-flight signal.
    _sse_connections = app.state.sse_connections = {"n": 0}
    _sse_lock = threading.Lock()

    def _frame(event: str, payload: dict) -> str:
        # The trailing BLANK line terminates the frame. With a single "\n" the
        # browser buffers forever and no event ever fires, with no error
        # anywhere -- which is why the tests assert on it explicitly.
        return f"event: {event}\ndata: {json.dumps(payload)}\n\n"

    @app.get("/events")
    async def events(max_ticks: int | None = None, interval: float = 3.0,
                     floor: float = REBUILD_FLOOR_S, max_seconds: float = SSE_MAX_SECONDS):
        # `interval` keeps its name (many call sites already use it) but now
        # means the fallback wait timeout: the loop wakes on the notifier
        # instead of sleeping, and `interval` bounds how long it will wait
        # with no bump at all.
        with _sse_lock:
            if _sse_connections["n"] >= MAX_SSE_CONNECTIONS:
                return JSONResponse({"detail": "too many live connections"},
                                    status_code=503)
            _sse_connections["n"] += 1

        def live_signature(payload: dict) -> dict:
            # `queued`/`scheduled`/`dirty`/`attention` are all present in
            # EVERY payload shape this compares (both `full_update()` and the
            # faster `live_patch()` compute them the same way in
            # `_envelope`), so including them here is what lets an authored
            # mutation -- a handoff queued, a schedule created, a project
            # marked dirty -- reach the stream on its own, rather than only
            # ever surfacing on the next `generation` bump from a periodic
            # reindex. `git`/`burn` per card are deliberately NOT here:
            # `live_patch()` strips both from every card, so comparing them
            # against a full-update payload would spuriously fire on every
            # tick.
            return {
                "topbar": {
                    "running": payload["topbar"]["running"],
                    "queued": payload["topbar"]["queued"],
                    "scheduled": payload["topbar"]["scheduled"],
                    "dirty": payload["topbar"]["dirty"],
                    "attention": payload["topbar"]["attention"],
                },
                "diagnostics": payload["diagnostics"],
                "freshness": payload["freshness"],
                "cards": {
                    project_id: {"live": card["live"]}
                    for project_id, card in payload["cards"].items()
                },
                "unattributed": payload["unattributed"],
                "refresh": {"error": payload["refresh"]["error"]},
            }

        async def stream():
            started = time.monotonic()
            ticks = 0
            previous = None
            previous_generation = None
            previous_live_signature = None
            since = app.state.notifier.revision   # captured BEFORE the first build
            try:
                while True:
                    status = refresh_coordinator.status_snapshot()
                    built_at = time.monotonic()
                    if previous is None:
                        payload = await run_in_threadpool(dashboard_builder.full_update)
                        yield _frame("snapshot", payload)
                        previous_generation = payload["generation"]
                        previous = payload
                        previous_live_signature = live_signature(payload)
                    elif status.generation != previous_generation:
                        payload = await run_in_threadpool(dashboard_builder.full_update)
                        yield _frame("update", payload)
                        previous_generation = payload["generation"]
                        previous = payload
                        previous_live_signature = live_signature(payload)
                    else:
                        payload = await run_in_threadpool(dashboard_builder.live_patch)
                        current_live_signature = live_signature(payload)
                        if current_live_signature != previous_live_signature:
                            yield _frame("update", payload)
                        previous = payload
                        previous_live_signature = current_live_signature
                    ticks += 1

                    if max_ticks is not None and ticks >= max_ticks:
                        break
                    if time.monotonic() - started >= max_seconds:
                        # Cap the stream and tell the client to resync rather
                        # than running an unbounded generator. EventSource
                        # reconnects on its own and gets a fresh snapshot.
                        yield _frame("refresh", {"reason": "stream capped"})
                        break

                    # Rebuild floor: never re-probe faster than `floor`. A
                    # bump wakes `wait` early, but the remainder is slept out
                    # first so a storm of bumps still can't drive the probe
                    # cost above one rebuild per `floor` seconds.
                    elapsed = time.monotonic() - built_at
                    if elapsed < floor:
                        await asyncio.sleep(floor - elapsed)
                    # Wait for the next change (or the fallback timeout). The
                    # store lock is NOT held here, and neither is a threadpool
                    # worker: an idle connection is parked on a future.
                    since = await app.state.notifier.wait_async(
                        since=since, timeout=interval
                    )
                    yield ": heartbeat\n\n"
            finally:
                with _sse_lock:
                    _sse_connections["n"] -= 1

        return StreamingResponse(
            stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def _diagnostics(state: AgentsState | None = None) -> dict:
        return diagnostics.collect(store, cfg, update_checker, state)

    @app.get("/api/diagnostics")
    def api_diagnostics():
        return _diagnostics()

    @app.get("/diagnostics", response_class=HTMLResponse)
    def diagnostics_view(request: Request):
        diag = _diagnostics()
        return templates.TemplateResponse(
            request, "diagnostics.html",
            {
                "diag": diag,
                "alert": diagnostics.needs_attention(diag),
                "attention": diagnostics.attention_items(diag),
                "active": "diagnostics",
                "layout": _layout_for(request),
            },
        )

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        # ONE probe for the whole page, threaded into both `build_cards` and
        # `build_overview` so the two can never disagree about what is
        # running. The per-project cards, compose/launch/handoff surface,
        # scheduled-runs detail, and hidden-projects panel all moved off `/`
        # in earlier milestones -- they render at `/project/{id}`,
        # `/schedule`, and `/projects` now, which is why this route no longer
        # builds any of them.
        now = now_epoch()
        probe = dashboard_builder._live_state(now)
        cards = build_cards(store, cfg, agents_fn=lambda: probe,
                            debouncer=None, hook_state=None, git_cache=git_cache)
        # The app's own coordinator, not a fresh one: it is the only one that
        # has run a refresh, so it is the only one whose status can say
        # anything but the pristine default. Without it the Overview's
        # freshness strip and the sidebar's -- which reads
        # `app.state.refresh_coordinator` -- could disagree on the same page.
        model = build_overview(store, cfg, live_state=probe, cards=cards, now=now,
                               git_cache=git_cache,
                               coordinator=app.state.refresh_coordinator)
        return templates.TemplateResponse(
            request,
            "overview.html",
            {
                "model": model,
                # `model.diagnostics_alert` comes from the live envelope's
                # `diagnostics.alert`, which IS `diagnostics.needs_attention`
                # called on this same snapshot -- so reusing it here, rather
                # than probing a second time, cannot let the header disagree
                # with the model it was computed from. That was written as an
                # assertion before it was true: the envelope used to re-derive
                # the rule inline, and only the /diagnostics page called the
                # predicate.
                "diag_alert": model.diagnostics_alert,
                "active": "overview",
                "layout": _layout_for(request),
            },
        )

    @app.get("/projects", response_class=HTMLResponse)
    def projects_view(request: Request):
        model = build_projects(store, cfg, git_cache=git_cache)
        return templates.TemplateResponse(
            request,
            "projects.html",
            {
                "rows": model.rows,
                "counts": model.counts,
                "hidden": model.hidden,
                "active": "projects",
                "layout": _layout_for(request),
            },
        )

    @app.get("/project/{project_id}", response_class=HTMLResponse)
    def detail(
        request: Request, project_id: int, tab: str = "current",
        page: int = Query(0, ge=0),
        sort: str | None = None,
        direction: str | None = Query(None, alias="dir"),
        filter_value: str | None = Query(None, alias="filter"),
    ):
        # One live probe for the whole page view, shared between the workspace
        # model and the cross-project token total below -- the same "probe
        # once per view" rule the dashboard route already follows.
        #
        # `sort`/`dir`/`filter` drive the history tables' P2 controls;
        # `build_workspace` normalizes each against the selected tab's whitelist
        # and facet set (an unknown value falls back to the default), the same
        # "unknown -> default" contract `tab`/`page` already follow, so a
        # hand-typed or hostile value never 400s or reaches the SQL raw.
        now = now_epoch()
        probe = dashboard_builder._live_state(now)
        model = build_workspace(store, cfg, project_id, tab, page=page,
                                sort=sort, direction=direction,
                                filter_value=filter_value,
                                live_state=probe, git_cache=git_cache)
        if model is None:
            raise HTTPException(status_code=404, detail="unknown project")
        return templates.TemplateResponse(
            request,
            "project.html",
            {
                "model": model,
                "active": "projects",
                # The workspace is a swap target: with the fragment header the
                # router swaps it (and its tabs/sort/filter) into the persistent
                # shell instead of tearing the shell down on every click.
                "layout": _layout_for(request),
                # The schedule mini-form's hint line reads the same
                # across-every-project total the dashboard's own compose box
                # shows -- one SQL aggregate over active projects, rather than
                # a Python sum of one query per project (or, worse, building
                # every card again just to add `tokens_5h` back up).
                "totals": {"last_5h": store.token_totals_all(now - FIVE_HOURS)},
            },
        )

    @app.get("/schedule", response_class=HTMLResponse)
    def schedule_view_route(
        request: Request, view: str = "upcoming", page: int = Query(0, ge=0),
        status: str | None = None,
    ):
        # An unrecognized `view` (or `status`) never 400s or blanks the page --
        # `build_schedule` itself normalizes both, the same "unknown
        # tab/view/filter -> default" contract every other route in the
        # redesign follows.
        model = build_schedule(store, view=view, page=page, status=status)
        return templates.TemplateResponse(
            request,
            "schedule.html",
            {
                "model": model,
                "active": "schedule",
                "layout": _layout_for(request),
            },
        )

    @app.get("/settings", response_class=HTMLResponse)
    def settings_route(request: Request):
        # Read-only page (spec: no new write API) -- `build_settings` only
        # reads `cfg` and, for status purposes only, the real
        # `~/.claude/settings.json`; no `settings_path` override here, so a
        # test hitting this route relies on the conftest guard to keep that
        # read off the developer's real file.
        model = build_settings(cfg)
        return templates.TemplateResponse(
            request,
            "settings.html",
            {
                "model": model,
                "active": "settings",
                "layout": _layout_for(request),
            },
        )

    @app.get("/api/projects")
    def projects():
        return [dict(r) for r in store.projects()]

    @app.patch("/api/projects/{project_id}")
    def patch_project(project_id: int, body: ProjectPatch):
        """Hide a project from the dashboard, archive it, or restore it.

        The existence check is not decoration: `set_project_status` is a bare
        UPDATE with no rowcount check, so an unknown id would otherwise be a 200
        that changed nothing -- indistinguishable, at the far end of a `fetch()`,
        from a hide that worked.
        """
        if store.get_project(project_id) is None:
            raise HTTPException(status_code=404, detail="unknown project")
        if body.status is not None:
            store.set_project_status(project_id, body.status)
        if body.pinned is not None:
            store.set_project_pinned(project_id, body.pinned)
        return dict(store.get_project(project_id))

    @app.post("/api/refresh")
    def refresh():
        result = refresh_coordinator.run_once()
        return dashboard_builder.full_update(refresh=result)

    # --- handoffs and launching ----------------------------------------------
    #
    # Mounted from `routes_handoffs`: capture and consume are two halves of one
    # contract, so they share a module rather than a boundary.
    app.include_router(
        build_handoffs_router(
            store=store,
            cfg=cfg,
            launch_fn=launch_fn,
            notify=lambda: app.state.notifier.bump(),
        )
    )

    # --- scheduled runs -------------------------------------------------------
    #
    # Mounted from `routes_schedule` rather than declared here. `notify` is a
    # callable, not the notifier itself, so the `app.state.notifier` lookup
    # stays lazy exactly as it was when these handlers were inline.
    app.include_router(
        build_schedule_router(
            store=store,
            cfg=cfg,
            launch_fn=launch_fn,
            notify=lambda: app.state.notifier.bump(),
        )
    )

    # --- self-update ----------------------------------------------------------
    #
    # A local-only maintenance action, guarded by three checks stacked on top
    # of `_same_origin_writes_only` above (which already enforces the `Origin`
    # leg for every unsafe method): a per-install bearer token, `Sec-Fetch-Site`,
    # and an exact match against the SHA the checker itself is currently
    # offering. Together they are what makes this safe to expose as a same-page
    # button: no cross-site page can read the token or forge the header, and no
    # request -- however it got the token -- can install anything but the
    # concrete commit already surfaced as `behind`.

    @app.post("/api/update")
    def api_update(request: Request, payload: UpdateIn):
        # 1) Dual-credential leg. The global gate has already admitted this
        #    request on EITHER the auth bearer, the update bearer (dual-
        #    accepted at the gate on this path only), or the session cookie.
        #    This route's own leg still decides: only the UPDATE token, or
        #    the session cookie minted from the AUTH token, may authorize an
        #    install -- the auth bearer alone must not, or the two secrets
        #    would be one secret under two names and a leak of either opens
        #    the endpoint beside the whole panel. `compare_digest` avoids a
        #    timing oracle.
        expected = update.read_or_create_token()
        header = request.headers.get("authorization", "")
        presented = header[7:] if header.lower().startswith("bearer ") else ""
        cookie = request.cookies.get(auth.COOKIE_NAME)
        # Same single-fail-closed-point rule as the gate (above): no
        # caller-side `bool(cookie) and` pre-guard -- `cookie_valid` owns
        # the None/"" leg. `bearer_ok` keeps its `bool(presented) and`:
        # `secrets.compare_digest` raises TypeError on a None mismatched
        # type pair only for non-str, and presented is always str here, but
        # the bool() also short-circuits the empty-string compare the
        # update-core mutant anchors on -- do not touch that leg.
        cookie_ok = auth.cookie_valid(cookie, request.app.state.auth_token)
        bearer_ok = bool(presented) and secrets.compare_digest(presented, expected)
        if not (bearer_ok or cookie_ok):
            log.warning("refused /api/update: bad or missing token")
            raise HTTPException(status_code=403, detail="bad update token")
        # 2) Sec-Fetch-Site: a browser sets this and a page cannot forge it.
        #    Absent (a server-side client like the CLI) stays allowed; a
        #    cross-site/same-site value is refused. (Origin is already checked
        #    by `_same_origin_writes_only` for every unsafe method.)
        site = request.headers.get("sec-fetch-site")
        if site is not None and site not in ("same-origin", "none"):
            log.warning("refused /api/update: Sec-Fetch-Site=%r", site)
            raise HTTPException(status_code=403, detail="cross-site update refused")
        # 3) Install ONLY the exact SHA the check surfaced -- never a re-resolved
        #    @main. A mismatch means the panel's offer and the request disagree.
        snap = request.app.state.update_checker.snapshot()
        if snap.state != "behind" or payload.target_sha != snap.latest_sha:
            raise HTTPException(status_code=409,
                                detail="target SHA is not the currently offered update")
        # 4) Under a managed panel LaunchAgent, install ASYNCHRONOUSLY. An
        #    in-process `run_update` reinstalls the package but leaves THIS
        #    process running the old code until something restarts it -- so the
        #    panel would keep serving the superseded build. `bootstrap_updater`
        #    spawns the detached one-shot job that installs AND restarts the
        #    panel; we answer 202 immediately and the banner's reconnect reads
        #    the update-state file once the panel comes back. A manual `bridge
        #    serve` has no agent to relaunch it, so it keeps the synchronous
        #    in-process path and returns the UpdateResult JSON as before.
        if update.is_managed_launchagent():
            if not setup.bootstrap_updater(payload.target_sha):
                return JSONResponse(
                    {"ok": False,
                     "error": "could not start the background updater; "
                              "run `bridge update` to retry"},
                    status_code=500)
            return JSONResponse(
                {"accepted": True, "target_sha": payload.target_sha},
                status_code=202)
        return asdict(update.run_update(payload.target_sha))

    return app
