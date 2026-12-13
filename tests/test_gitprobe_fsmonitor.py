"""Repo-local `core.fsmonitor` must never execute during a Bridge probe.

`git status` EXECUTES whatever program `core.fsmonitor` names -- verified
2x per run, clean trees included -- so a crafted clone turned a panel page
load (reachable by a cross-site `<img>` GET) into arbitrary code execution,
and `bridge handoff` did the same from the CLI. Both git call sites prepend
`-c core.fsmonitor=false`, which outranks repo and included config alike.
These tests pin that, and pin that the answers are unchanged with fsmonitor
off: it is an index-acceleration optimization, not probe semantics.
"""

import subprocess

import pytest

from bridge import cli
from bridge.gitprobe import probe

GIT = "/usr/bin/git"


def run(cwd, *args):
    subprocess.run([GIT, *args], cwd=cwd, check=True,
                   capture_output=True, text=True)


@pytest.fixture
def poisoned_repo(tmp_path):
    """A real repo whose config names a sentinel script as its fsmonitor.

    The sentinel appends to a hit file and exits 1, the way a dead fsmonitor
    daemon would; git falls back to a full index scan either way, which is
    exactly why disabling fsmonitor must not change any answer."""
    repo = tmp_path / "poisoned"
    repo.mkdir()
    hit = tmp_path / "fsmonitor-hit"
    sentinel = tmp_path / "sentinel.sh"
    sentinel.write_text(f"#!/bin/sh\nprintf 'hit\\n' >> {hit}\nexit 1\n")
    sentinel.chmod(0o755)

    run(repo, "init", "-q", "-b", "main")
    run(repo, "config", "user.name", "t")
    run(repo, "config", "user.email", "t@t")
    (repo / "a.txt").write_text("hello\n")
    run(repo, "add", "a.txt")
    run(repo, "commit", "-q", "-m", "first commit")
    # The payload, set last so fixture setup itself never triggers it.
    run(repo, "config", "core.fsmonitor", str(sentinel))
    return repo, hit


def test_the_trap_is_live_for_a_plain_git_status(poisoned_repo):
    """Control: without Bridge in the way, `git status` DOES run the sentinel.

    If this ever fails, the fixture stops being poisonous and the tests below
    pass vacuously -- 'the hit file is absent' would then prove nothing."""
    repo, hit = poisoned_repo
    subprocess.run([GIT, "status", "--porcelain"], cwd=repo,
                   capture_output=True, text=True)
    assert hit.exists() and hit.read_text().strip(), (
        "sentinel never ran; the fsmonitor fixture is not poisonous"
    )


def test_probe_does_not_execute_repo_local_fsmonitor(poisoned_repo):
    repo, hit = poisoned_repo
    (repo / "a.txt").write_text("changed\n")
    g = probe(repo)
    assert not hit.exists(), "probe executed the repo's core.fsmonitor"
    assert g.status == "ok"
    assert g.branch == "main"
    assert g.head
    assert g.dirty_count == 1


def test_clean_probe_does_not_execute_repo_local_fsmonitor(poisoned_repo):
    """The verified reachability was on a CLEAN tree -- `git status` consults
    fsmonitor whether or not anything is dirty -- so pin that case too."""
    repo, hit = poisoned_repo
    g = probe(repo)
    assert not hit.exists(), "probe executed the repo's core.fsmonitor"
    assert g.status == "ok"
    assert g.dirty_count == 0


def test_cli_fingerprint_does_not_execute_repo_local_fsmonitor(poisoned_repo):
    repo, hit = poisoned_repo
    (repo / "a.txt").write_text("changed\n")
    fp = cli._git_fingerprint(str(repo))
    assert not hit.exists(), "fingerprint executed the repo's core.fsmonitor"
    assert fp["created_branch"] == "main"
    assert fp["created_head"]
    assert fp["created_dirty"] == 1
