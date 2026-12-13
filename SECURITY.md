# Security

## Reporting a vulnerability

Please report security issues privately rather than opening a public issue.

security contact: sheth.mit@northeastern.edu

Include what you found, how to reproduce it, and the impact you'd expect. A
response should follow within a few days.

## How updates are trusted

Bridge resolves the latest `main` commit over HTTPS from
`github.com/mit112/bridge` (`git ls-remote`) and installs that exact SHA —
never a floating ref. Trust rests on GitHub HTTPS plus a branch-protected
`main`; there is no separate artifact signing step.

The local panel binds to `127.0.0.1` only, requires the loopback auth token
above for every route (one-time fragment bootstrap mints an HttpOnly cookie;
CLI clients verify the listener via an HMAC probe before sending it), and the
update endpoint (`POST /api/update`) additionally requires its own per-install
token plus same-site checks, so a page in your browser (or anything off the
loopback interface) cannot trigger an update or reach the panel.

## Scope

Bridge is a single-user, local-machine tool whose HTTP surface is gated by a
loopback token (`~/.bridge/auth-token`, 0600) — see
[README.md § Scope and safety](README.md#scope-and-safety) for what that does
and doesn't cover. Reports about the panel being reachable from other processes
running as the same local user are expected behavior (the token file is
readable by them by design), not a vulnerability; reports about it being
reachable from off-loopback, or bypassing the token without it, are in scope.
