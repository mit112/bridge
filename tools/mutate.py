#!/usr/bin/env python3
"""The falsification gate: `make mutate` and CI's self-test step.

`tools/falsify.py` exits 1 whenever anything survives, which is exactly right
for a real spec and exactly wrong for `harness-selftest.json` — that spec is
*designed* to produce one CAUGHT and one SURVIVED, proving the harness can
tell the difference. The old Makefile line ran it with `@-` (ignore errors),
so a harness that had rotted into always-CAUGHT or always-SURVIVED still
reported success and never failed CI.

This wrapper makes the self-test assertable: it runs the self-test spec and
requires BOTH verdict lines (one SELFTEST CAUGHT, one SELFTEST SURVIVED) and
the `1/2 mutations caught` summary. A harness that cannot distinguish lands
on neither pattern and the gate goes red instead of silently green.

`make mutate` calls this first, then loops every other spec (each must be
all-CAUGHT) without stopping at the first survivor, so one unguarded
behaviour never hides the others.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SELFTEST = "tools/mutations/harness-selftest.json"
EXPECTED_LINES = (
    "### CAUGHT: SELFTEST/must-be-CAUGHT",
    "### SURVIVED: SELFTEST/must-be-SURVIVED",
    "1/2 mutations caught",
)


def _run_selftest() -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "tools/falsify.py", "--spec", SELFTEST],
        cwd=REPO, capture_output=True, text=True,
    )


def selftest_ok(proc: subprocess.CompletedProcess) -> bool:
    out = (proc.stdout or "") + (proc.stderr or "")
    return all(line in out for line in EXPECTED_LINES)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--selftest"]:
        print("== harness self-check (one mutation MUST be caught, one MUST survive)")
        proc = _run_selftest()
        print(proc.stdout, end="")
        print(proc.stderr, end="", file=sys.stderr)
        if not selftest_ok(proc):
            print(
                "\nFAIL: harness self-test did not produce the expected "
                "'1 CAUGHT / 1 SURVIVED' verdicts.\n"
                "The falsification harness no longer distinguishes a caught "
                "mutation from a survived one, so every other spec's verdict "
                "is untrustworthy. Expected lines:\n  "
                + "\n  ".join(EXPECTED_LINES),
                file=sys.stderr,
            )
            return 1
        print("harness self-check OK: 1 caught / 1 survived")
        return 0

    if args:
        print(f"unknown arguments: {args!r}\nusage: tools/mutate.py [--selftest]",
              file=sys.stderr)
        return 2

    # Full run: self-test first (must pass), then every other spec, reporting
    # all survivors rather than stopping at the first.
    if main(["--selftest"]) != 0:
        return 1
    failed: list[str] = []
    for spec in sorted((REPO / "tools" / "mutations").glob("*.json")):
        if spec.name == "harness-selftest.json":
            continue
        print(f"\n== {spec.relative_to(REPO)}")
        proc = subprocess.run(
            [sys.executable, "tools/falsify.py", "--spec", str(spec)],
            cwd=REPO,
        )
        if proc.returncode != 0:
            failed.append(str(spec.relative_to(REPO)))
    if failed:
        print("\nspecs with a surviving mutation: " + " ".join(failed))
        return 1
    print("\nevery mutation caught")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
