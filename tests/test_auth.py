"""Loopback token auth: file token, bootstrap exchange, and the outer gate.

The suite authenticates centrally (`tests/conftest.py`); these tests drive the
REAL bootstrap route with production wiring, because a fixture that injects a
cookie bypassing `create_app`'s default seam proves nothing about the gate a
fresh install actually runs.
"""

import os
import re
import stat
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bridge import auth
from bridge.api import create_app
from bridge.config import load
from bridge.store import Store
from tests.conftest import fake_launch_fn


def _cfg(tmp_path):
    return load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "spool",
                 "claude_projects_dir": tmp_path / "p"})


def _client(tmp_path, **kwargs):
    (tmp_path / "p").mkdir(exist_ok=True)
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    client = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn,
                                   **kwargs))
    return client, store


def _cold_client(tmp_path, **kwargs):
    """A client with the conftest session REMOVED.

    The autouse fixture authenticates every client through the real
    exchange; tests of the gate itself declare the cold case by clearing
    the jar -- one authentication mechanism, audited once, and the cold
    client is visible in the test that owns it.
    """
    client, store = _client(tmp_path, **kwargs)
    client.cookies.clear()
    return client, store


def _exchange(client, token: str):
    """Drive the fragment exchange exactly as auth-url's URL lands it:
    bare GET for the standalone page, then POST the fragment token in the
    BODY (never a `?token=` query -- B2: uvicorn would log it)."""
    r = client.get("/bootstrap", follow_redirects=False)
    assert r.status_code == 200
    return client.post("/bootstrap", data={"token": token},
                       follow_redirects=False)


# --- token file ---------------------------------------------------------------


def test_token_file_created_0600_and_stable():
    t1 = auth.read_or_create_token()
    assert len(t1) >= 32
    path = auth.token_path()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert auth.read_or_create_token() == t1
    assert path.read_text(encoding="utf-8").strip() == t1


def test_bridge_dir_created_0700_when_it_does_not_exist():
    """`mkdir(parents=True)` without a mode inherits the umask (0755), so the
    only thing protecting a 0600 file would be a parent that happens to be
    0700. The parent chain is mkdir'd AND chmod'd 0700 on every load."""
    bridge_dir = Path.home() / ".bridge"
    assert not bridge_dir.exists()
    auth.read_or_create_token()
    assert stat.S_IMODE(os.stat(bridge_dir).st_mode) == 0o700


def test_token_file_tightened_to_0600_on_every_load():
    path = auth.token_path()
    token = auth.read_or_create_token()
    os.chmod(path, 0o644)
    assert auth.read_or_create_token() == token
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_corrupt_token_file_fails_closed():
    """An empty file is corruption (a crashed first create, or tampering) --
    silently minting a new token would invalidate every cookie the user
    holds and hide the breakage. Fail closed with a clear error."""
    path = auth.token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    with pytest.raises(auth.AuthError):
        auth.read_or_create_token()


def test_concurrent_first_reads_converge_on_one_token():
    results: list[str] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(8)

    def read():
        try:
            barrier.wait()
            results.append(auth.read_or_create_token())
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=read) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    assert len(set(results)) == 1


# --- bootstrap exchange -------------------------------------------------------


def test_fragment_exchange_sets_httponly_cookie_and_redirects(tmp_path):
    """V1: parse the REAL Set-Cookie and assert parsed attribute VALUES, not
    substrings -- `"Path=/" in s` survives `path="/"`→`path="/bootstrap"`
    and `"Max-Age=" in s` survives `max_age=0`. Each panel-auth G2 mutant
    must die here on its own attribute."""
    from http.cookies import SimpleCookie

    c, store = _client(tmp_path)
    token = auth.read_or_create_token()
    exch = _exchange(c, token)
    assert exch.status_code == 303
    assert exch.headers["location"] == "/"
    set_cookie = exch.headers.get("set-cookie", "")
    parsed = SimpleCookie()
    parsed.load(set_cookie)
    assert "bridge_session" in parsed
    morsel = parsed["bridge_session"]
    assert morsel.value and morsel.value != token
    # SimpleCookie parses a bare flag attribute as True; compare exactly.
    assert morsel["httponly"] is True, "HttpOnly must be present"
    assert morsel["samesite"].lower() == "lax"
    assert morsel["path"] == "/"
    assert morsel["max-age"] == str(auth.COOKIE_MAX_AGE_S)
    assert not morsel["secure"], "no Secure on plain-http loopback"
    assert token not in set_cookie
    assert token not in exch.text
    store.close()


def test_exchange_credential_is_one_time_and_short_lived(tmp_path):
    """The signed-credential presentation (scripted clients): works once,
    replay refused. Minted directly via `auth.exchange_credential` -- the
    GET page no longer embeds one (B2 deleted the `?token=` leg)."""
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    exch = auth.exchange_credential(token)
    first = c.post("/bootstrap", data={"exchange": exch},
                   follow_redirects=False)
    assert first.status_code == 303
    replay = c.post("/bootstrap", data={"exchange": exch},
                    follow_redirects=False)
    assert replay.status_code in (401, 403)
    assert "bridge_session=" not in replay.headers.get("set-cookie", "")
    store.close()


def test_fragment_token_flow_is_the_real_browser_path(tmp_path):
    """`bridge auth-url` hands out `/bootstrap#<token>`: a bare GET (no
    query) must serve the standalone page, and the script's POST of the
    fragment token in the BODY must mint the cookie. A regression that
    gates the GET page on `?token=` 403s the exact URL the command prints."""
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    page = c.get("/bootstrap", follow_redirects=False)
    assert page.status_code == 200
    assert token not in page.text
    exch = c.post("/bootstrap", data={"token": token},
                  follow_redirects=False)
    assert exch.status_code == 303
    assert "bridge_session=" in exch.headers.get("set-cookie", "")
    assert c.get("/api/diagnostics").status_code == 200
    store.close()


def test_bootstrap_with_wrong_token_grants_nothing(tmp_path):
    c, store = _cold_client(tmp_path)
    auth.read_or_create_token()
    # Fragment flow with a garbage token: POST is the decision point now.
    r = c.post("/bootstrap", data={"token": "garbage-token"},
               follow_redirects=False)
    assert r.status_code in (401, 403)
    assert "bridge_session=" not in r.headers.get("set-cookie", "")
    # And no session was minted behind its back.
    assert c.get("/api/diagnostics").status_code in (401, 403)
    store.close()


def test_bootstrap_empty_fragment_token_grants_nothing(tmp_path):
    """The empty leg of `auth.token_valid`, reached through the real POST:
    an empty (or absent-value) fragment token must 403 and mint no cookie.

    This is the falsify witness for the missing-header mutant
    (`if not presented: return True`): under it, `token_valid("")` returns
    True, the POST below answers 303 with a Set-Cookie, and this test fails
    on both assertions. The gate path is the second witness
    (`test_unauthenticated_api_gets_401_json` sends no header at all).
    """
    c, store = _cold_client(tmp_path)
    auth.read_or_create_token()
    # Explicitly empty fragment token (the script always submits the field).
    r = c.post("/bootstrap", data={"token": ""}, follow_redirects=False)
    assert r.status_code == 403
    assert "bridge_session=" not in r.headers.get("set-cookie", "")
    # And no session was minted behind its back.
    assert c.get("/api/diagnostics").status_code == 401
    store.close()


def test_bootstrap_page_never_prints_the_token(tmp_path):
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    r = c.get("/bootstrap", follow_redirects=False)
    assert r.status_code == 200
    assert token not in r.text
    assert "bridge-update-token" not in r.text
    # Standalone shell: no base.html chrome, no SSE wiring.
    assert "sidebar__nav" not in r.text
    assert "/static/live.js" not in r.text
    store.close()


def test_auth_url_uses_fragment_only_never_query(tmp_path):
    """B2 access-log surface: every URL this code emits carries the token in
    the fragment (`#`), never a `?token=` query uvicorn would log verbatim."""
    from bridge.cli import _bootstrap_url
    from bridge.config import load as _load

    cfg = _load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "s"})
    url = _bootstrap_url(cfg)
    assert "?token=" not in url
    assert "#" in url
    assert url.split("#", 1)[1] == auth.read_or_create_token()


def test_bootstrap_get_with_query_token_does_not_mint_cookie(tmp_path):
    """B2: even if a caller sends `?token=`, the GET must not honor it as a
    credential presentation (the query would be in the access log)."""
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    r = c.get("/bootstrap", params={"token": token}, follow_redirects=False)
    assert r.status_code == 200  # page only; no cookie minted by GET
    assert "bridge_session=" not in r.headers.get("set-cookie", "")
    assert c.get("/api/diagnostics").status_code == 401
    store.close()


def test_probe_hmac_domain_separated_from_cookie(tmp_path):
    """B1 regression: the probe accepts an arbitrary client nonce, so
    nonce == the cookie domain must NOT mint the cookie value."""
    token = auth.read_or_create_token()
    assert auth.probe_hmac(token, "bridge-auth-v1:") != auth.cookie_value(token)
    assert auth.probe_hmac(token, "bridge-exchange-v1:") != auth.cookie_value(token)


def test_probe_with_cookie_domain_nonce_does_not_mint_cookie(tmp_path):
    """B1 end-to-end: POST the probe with nonce `bridge-auth-v1:`, then try
    to use the returned HMAC as a session cookie -- must be refused."""
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    r = c.post("/api/auth-probe", json={"nonce": "bridge-auth-v1:"})
    assert r.status_code == 200
    stolen = r.json()["hmac"]
    assert stolen != token
    c.cookies.set("bridge_session", stolen, domain="127.0.0.1")
    assert c.get("/api/diagnostics").status_code in (401, 403)
    store.close()


def test_expired_exchange_credential_refused(tmp_path):
    c, store = _client(tmp_path)
    token = auth.read_or_create_token()
    expired = auth.exchange_credential(token, issued_at=0)
    r = c.post("/bootstrap", data={"exchange": expired},
               follow_redirects=False)
    assert r.status_code in (401, 403)
    store.close()


# --- the gate -----------------------------------------------------------------


def test_unauthenticated_root_gets_signin_page_without_token(tmp_path):
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    r = c.get("/")
    assert r.status_code == 401
    assert token not in r.text
    assert "bridge-update-token" not in r.text
    store.close()


def test_default_seam_refuses_without_any_auth_config(tmp_path):
    """Zero auth configuration: the default seam is the token file, and with
    no cookie/bearer the gate must refuse. A fixture-injected bypass would
    make this pass vacuously, so this uses a bare client."""
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    assert c.get("/").status_code == 401
    assert c.get("/api/diagnostics").status_code == 401
    assert token not in c.get("/").text
    store.close()


def test_unauthenticated_api_gets_401_json(tmp_path):
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    for path in ("/api/handoffs", "/api/diagnostics", "/api/projects"):
        r = c.get(path, params={"project_path": "/p"})
        assert r.status_code == 401, path
        assert token not in r.text
    store.close()


def test_unauthenticated_events_refused(tmp_path):
    c, store = _cold_client(tmp_path)
    r = c.get("/events?max_ticks=1&interval=0")
    assert r.status_code in (401, 403)
    store.close()


def test_valid_bearer_authenticates_api(tmp_path):
    c, store = _client(tmp_path)
    token = auth.read_or_create_token()
    r = c.get("/api/diagnostics",
              headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    store.close()


def test_wrong_bearer_rejected_401(tmp_path):
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    near = token[:-1] + ("A" if token[-1] != "A" else "B")
    r = c.get("/api/diagnostics",
              headers={"Authorization": f"Bearer {near}"})
    assert r.status_code in (401, 403)
    store.close()


def test_cookie_authenticates_events(tmp_path):
    """`EventSource` cannot send headers; the cookie must carry `/events`."""
    c, store = _client(tmp_path)
    token = auth.read_or_create_token()
    assert _exchange(c, token).status_code == 303
    with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
        assert r.status_code == 200
        body = "".join(r.iter_text())
    assert "snapshot" in body
    assert token not in body
    store.close()


def test_tampered_cookie_rejected(tmp_path):
    c, store = _client(tmp_path)
    token = auth.read_or_create_token()
    c.cookies.set("bridge_session", "tampered-value", domain="127.0.0.1")
    assert c.get("/api/diagnostics").status_code in (401, 403)
    good = auth.cookie_value(token)
    flipped = good[:-1] + ("A" if good[-1] != "A" else "B")
    c.cookies.set("bridge_session", flipped, domain="127.0.0.1")
    r2 = c.get("/api/diagnostics")
    assert r2.status_code in (401, 403)
    assert token not in r2.text
    store.close()


def test_bad_host_without_auth_gets_host_refusal_not_login(tmp_path):
    c, store = _cold_client(tmp_path)
    r = c.get("/", headers={"Host": "evil.example:8787"})
    assert r.status_code == 403
    store.close()



def test_token_absent_from_every_response_after_bootstrap(tmp_path):
    c, store = _client(tmp_path)
    token = auth.read_or_create_token()
    assert _exchange(c, token).status_code == 303
    for path in ("/", "/projects", "/schedule", "/diagnostics", "/settings"):
        r = c.get(path, follow_redirects=True)
        assert r.status_code == 200, path
        assert token not in r.text, path
        assert 'name="bridge-update-token"' not in r.text, path
    assert token not in c.get("/api/diagnostics").text
    r404 = c.get("/no-such-path-xyz")
    assert r404.status_code == 404
    assert token not in r404.text
    store.close()


def test_cookie_survives_panel_restart(tmp_path):
    """The cookie is signed from the FILE token, never a per-process secret:
    a cookie minted by one app instance must authenticate a fresh instance
    reading the same token file (restart and self-update alike)."""
    token = auth.read_or_create_token()
    signed = auth.cookie_value(token)
    assert auth.cookie_valid(signed, token) is True
    c, store = _client(tmp_path)
    c.cookies.set("bridge_session", signed, domain="127.0.0.1")
    assert c.get("/api/diagnostics").status_code == 200
    store.close()


def test_cookie_authenticates_on_localhost_host_too(tmp_path):
    """Bootstrap succeeds on every accepted loopback hostname: a cookie
    minted via `localhost` must authenticate a `localhost` request."""
    c, store = _client(tmp_path)
    token = auth.read_or_create_token()
    exch = _exchange(c, token)
    assert exch.status_code == 303
    r = c.get("/api/diagnostics", headers={"Host": "localhost:8787"})
    assert r.status_code == 200
    store.close()


def test_auth_probe_returns_hmac_and_never_the_token(tmp_path):
    """The verify-then-send probe: proof of possession without disclosure.
    The response carries only the HMAC of the client's nonce."""
    c, store = _cold_client(tmp_path)
    token = auth.read_or_create_token()
    nonce = "test-nonce-123"
    r = c.post("/api/auth-probe", json={"nonce": nonce})
    assert r.status_code == 200
    assert token not in r.text
    expected = auth.probe_hmac(token, nonce)
    assert r.json()["hmac"] == expected
    store.close()


def test_hooks_route_exempt_and_still_answers_200(tmp_path):
    """The gate exempts `/api/hooks` (verifier verdict): the handler must
    always answer 200, and needs_input has no other source, so a 401 here
    would silently drop the waiting-on-human signal. Residual risk is a
    forged 10-minute in-memory overlay -- nothing persists or launches."""
    c, store = _cold_client(tmp_path)
    r = c.post("/api/hooks", json={"session_id": "s",
                                   "hook_event_name": "SessionStart"})
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    # Everything else stays gated: the same unauthenticated client is
    # refused a real API read.
    assert c.get("/api/handoff", params={"project_path": "/p"}).status_code == 401
    store.close()


def test_no_meta_token_in_any_template_source():
    root = Path(__file__).resolve().parent.parent / "src" / "bridge"
    for path in (*root.glob("templates/*.html"), *root.glob("static/*.js")):
        assert "bridge-update-token" not in path.read_text(), path.name


def test_create_app_auth_param_defaults_to_token_file(tmp_path):
    """The factory takes an optional `auth_token` seam defaulting to the file
    token, so the ~40 existing call sites need no change."""
    c, store = _client(tmp_path, auth_token="unit-test-token")
    r = c.get("/api/diagnostics",
              headers={"Authorization": "Bearer unit-test-token"})
    assert r.status_code == 200
    store.close()
