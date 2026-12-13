"""Loopback authentication: the panel's token file, signed cookies, and the
bootstrap exchange credential.

This token is a SEPARATE secret from `update.read_or_create_token`: that one
owns only the self-update endpoint (whose blast radius is bounded by the
pinned-SHA and Sec-Fetch-Site legs), while this one gates the whole panel --
including session launches with `bypassPermissions`. Conflating them would
let a leak of the update bearer (rendered into pages by an older build) open
every route. The auth token is never rendered anywhere; the only way it
leaves the file is `bridge auth-url`, on the user's own terminal.

Everything here derives from the token FILE, never from per-process state:
the session cookie is an HMAC of the file token, so it survives panel
restarts and self-update reinstalls (which restart the panel under a new
process). Rotating the token -- replacing the file and restarting -- is the
only way old credentials die, exactly as the brief scopes it.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

COOKIE_NAME = "bridge_session"
# Long-lived because there is no refresh flow: the panel is a local tool and
# the cookie is re-minted only by a fresh bootstrap exchange. A year keeps
# "cookie expired" out of ordinary use without pretending the cookie is
# permanent -- expiry is recoverable via `bridge auth-url`.
COOKIE_MAX_AGE_S = 365 * 24 * 60 * 60
# The bootstrap exchange credential: a signed, expiring pointer at the token,
# NOT the token itself. Delivered in a URL fragment (which browsers never send
# to the server, so it cannot land in access logs or Referer headers) and
# exchanged by POST for the cookie. 120s bounds the window a leaked link --
# a shoulder-surfed terminal, a proctored paste -- stays useful, and every
# credential is single-use under a lock, so replay is refused even inside the
# window.
EXCHANGE_TTL_S = 120

_DOMAIN = b"bridge-auth-v1"
_EXCHANGE_DOMAIN = b"bridge-exchange-v1"
# Probe domain is DISTINCT from both above and always prefixed: the probe
# accepts an arbitrary client nonce, so an unprefixed HMAC(token, nonce)
# would let nonce="bridge-auth-v1:" mint the cookie value unauthenticated
# (B1). Every HMAC use in this module is domain-separated: cookie
# (`_DOMAIN`), exchange (`_EXCHANGE_DOMAIN`), probe (`_PROBE_DOMAIN`).
_PROBE_DOMAIN = b"bridge-probe-v1"


class AuthError(Exception):
    """The token file is unreadable or corrupt. Fail closed, loudly.

    Silently minting a replacement would invalidate every cookie the user
    holds and hide breakage (a crashed first create, a truncated write, a
    tampered file) behind a panel that merely looks unauthenticated."""


def token_path() -> Path:
    """Where the auth token lives: `~/.bridge/auth-token`.

    Resolved via `Path.home()` at call time (never a frozen module constant),
    so the test suite's HOME redirection lands it in the same tmp home as
    every other home-derived path -- one place, guarded like the rest."""
    return Path.home() / ".bridge" / "auth-token"


def _ensure_private_dir(path: Path) -> None:
    """mkdir + chmod 0700 the parent chain's Bridge directory.

    `mkdir(parents=True)` without a mode inherits the umask (0755), leaving
    the directory listable by every local user; applied on EVERY load (the
    `store.Store` precedent), so an older install's loose directory is
    corrected the next time the panel or CLI reads the token, not just a
    fresh one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)


def read_or_create_token() -> str:
    """Read the auth token, creating it 0600 on first use.

    Creation is O_EXCL create-or-read, never O_TRUNC: two processes racing
    the first read cannot truncate each other's write and split the panel
    between two tokens (the loser re-reads the winner's file). The file is
    chmod'd 0600 on every load, because an existing loose file must be
    tightened now, not only a newly created one. An empty/corrupt file
    raises `AuthError` instead of silently rotating -- see the class
    docstring."""
    path = token_path()
    _ensure_private_dir(path)
    for _attempt in range(8):
        if path.exists():
            try:
                existing = path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise AuthError(f"cannot read auth token at {path}: {exc}") from exc
            if not existing:
                # A racing creator's file is empty between os.open(O_EXCL)
                # and its write landing -- transient, so retry briefly
                # before concluding corruption. A persistently empty file
                # exhausts the retries and fails closed below.
                if _attempt < 7:
                    continue
                raise AuthError(
                    f"auth token file {path} is empty or corrupt; refusing to "
                    "silently rotate it (that would invalidate every session "
                    "cookie). Delete it to mint a fresh token."
                )
            os.chmod(path, 0o600)
            return existing
        token = secrets.token_urlsafe(32)
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue  # lost the race; loop back and read the winner's token
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.chmod(path, 0o600)
        return token
    raise AuthError(f"auth token at {path} could not be created after retries")


def read_token() -> str | None:
    """The token for a client that must not mint one: the CLI and hook-side
    probes READ the file the panel created. Minting one when no panel has
    ever run would create a secret nothing will ever validate against a
    second copy of -- it would simply 401 forever, and -- worse -- a failed
    `bridge launch` against a closed port would leave a credential file
    behind where the contract says nothing is left. READ-ONLY here: an
    absent file returns None ("no panel has run here yet"); callers proceed
    unauthenticated (and spool/refuse per their existing contracts). The
    minting paths are the panel itself (`create_app`'s default seam) and
    `bridge auth-url`/`bridge open`, which print/open a URL the user asked
    for."""
    path = token_path()
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not existing:
        return None
    try:
        os.chmod(path, 0o600)
        # Tighten the parent too, like `_ensure_private_dir` does on the
        # minting path: a read is the chance an older install's loose
        # directory gets corrected, and the panel may not run again for a
        # while after this CLI call.
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    return existing


def _sign(domain: bytes, token: str, extra: str = "") -> str:
    return hmac.new(
        token.encode("utf-8"), domain + b":" + extra.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def cookie_value(token: str) -> str:
    """The session cookie's value: an HMAC of the file token.

    Derived from the file (never process state) so it survives restarts, and
    never equal to the token itself, so it can appear in a Set-Cookie header
    without disclosing the credential it proves possession of."""
    return _sign(_DOMAIN, token)


def cookie_valid(presented: str | None, token: str) -> bool:
    """Constant-time check of a presented cookie against the file token."""
    if not presented:
        return False
    return hmac.compare_digest(presented, cookie_value(token))


def probe_hmac(token: str, nonce: str) -> str:
    """HMAC-SHA256 of a client nonce under the file token -- the
    verify-then-send proof.

    Domain-separated (`_PROBE_DOMAIN` prefix, via `_sign`): the probe
    endpoint accepts an ARBITRARY nonce from an unauthenticated caller, so
    a bare HMAC(token, nonce) would let nonce == the cookie domain mint a
    session cookie. With the prefix this output can never equal
    `cookie_value` or an exchange signature for any nonce.

    A squatter listening on the panel's port cannot forge this without the
    token file, so the CLI can verify WHICH process answered before it ever
    sends the long-lived bearer. The nonce is fresh per call (the client
    generates it), which kills replay; honours the honest limit in the
    architecture doc: a same-uid squatter reads the 0600 file directly and
    wins anyway -- this closes only the other-uid/accidental window."""
    return _sign(_PROBE_DOMAIN, token, nonce)


def token_valid(presented: str | None, token: str) -> bool:
    """Constant-time bearer check. `compare_digest` on the presented value
    directly: an early-exit `==` leaks the matching prefix length, which is
    why both comparisons in the gate go through it."""
    if not presented:
        return False
    return secrets.compare_digest(presented, token)


def exchange_credential(token: str, *, issued_at: int | None = None,
                        nonce: str | None = None) -> str:
    """A signed, expiring bootstrap credential: `<issued>.<nonce>.<sig>`.

    The signature covers the timestamp and a random nonce, so a credential
    cannot be forged without the token and cannot be re-dated by whoever
    holds one. Single-use is enforced by the gate's consumed-set (see
    `ExchangeSet`); expiry is checked here."""
    issued = int(time.time()) if issued_at is None else int(issued_at)
    nonce = nonce or secrets.token_urlsafe(16)
    sig = _sign(_EXCHANGE_DOMAIN, token, f"{issued}.{nonce}")
    return f"{issued}.{nonce}.{sig}"


def exchange_valid(presented: str | None, token: str, *,
                   now: int | None = None) -> bool:
    """Whether a presented exchange credential is well-formed, correctly
    signed, and inside its TTL. Consumption (single-use) is the caller's
    job; see `ExchangeSet.consume`."""
    if not presented:
        return False
    parts = presented.split(".")
    if len(parts) != 3:
        return False
    issued_s, nonce, sig = parts
    try:
        issued = int(issued_s)
    except ValueError:
        return False
    now = int(time.time()) if now is None else int(now)
    if not (0 <= now - issued <= EXCHANGE_TTL_S):
        return False
    expected = _sign(_EXCHANGE_DOMAIN, token, f"{issued_s}.{nonce}")
    return hmac.compare_digest(sig, expected)


class ExchangeSet:
    """The consumed exchange credentials, so each works exactly once.

    In-memory by design: a bootstrap credential lives for at most
    `EXCHANGE_TTL_S` seconds, so its consumed record need not outlive a
    panel restart -- after one, every pre-restart credential is expired
    anyway. The lock makes check-and-consume atomic: without it, two
    concurrent POSTs of the same credential could both pass the check
    before either records the consume.

    Bounded: each entry carries its issue time (parsed from the credential),
    and expired entries are swept on every consume, so the set cannot grow
    without bound however many bootstraps a long-lived panel serves. A
    hard cap is the backstop for a flood inside one TTL window: beyond it,
    oldest entries evict (a credential evicted early becomes replayable for
    the remainder of its 120s -- acceptable against a flood that is already
    DoS, and unreachable in honest use).
    """

    _MAX_ENTRIES = 4096

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._consumed: dict[str, int] = {}  # credential -> issued epoch

    def consume(self, credential: str) -> bool:
        """Atomically claim a credential. False if already consumed."""
        with self._lock:
            now = int(time.time())
            # Sweep expired entries (issued + TTL in the past) first.
            stale = [c for c, issued in self._consumed.items()
                     if now - issued > EXCHANGE_TTL_S]
            for c in stale:
                del self._consumed[c]
            if credential in self._consumed:
                return False
            # The credential's own timestamp bounds its record's life; an
            # unparsable one (never valid anyway) records as now.
            try:
                issued = int(credential.split(".", 1)[0])
            except (ValueError, IndexError):
                issued = now
            self._consumed[credential] = issued
            if len(self._consumed) > self._MAX_ENTRIES:
                oldest = sorted(self._consumed.items(),
                                  key=lambda kv: kv[1])[:len(self._consumed) - self._MAX_ENTRIES]
                for c, _ in oldest:
                    del self._consumed[c]
            return True
