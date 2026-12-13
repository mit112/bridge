import bridge.update as U


def _stub(monkeypatch, tmp_path, method="uv", verify=True, installer_exit=0):
    monkeypatch.setattr(U, "_update_dir", lambda: tmp_path)
    monkeypatch.setattr(U, "install_method", lambda: method)
    monkeypatch.setattr(U, "installed_sha", lambda: "a" * 40)
    calls = []
    def fake_installer(cmd, env, log_path):
        calls.append(cmd)
        return installer_exit
    monkeypatch.setattr(U, "_run_installer", fake_installer)
    monkeypatch.setattr(U, "_verify_fresh_pid", lambda sha: verify)
    # The brew path re-resolves HEAD before installing; None is the "resolve
    # failed" answer, which keeps the offered sha and so leaves every test
    # written before that re-resolve existed asserting what it always did.
    monkeypatch.setattr(U, "resolve_remote_sha", lambda *a, **k: None)
    return calls


def test_run_update_uv_success(monkeypatch, tmp_path):
    calls = _stub(monkeypatch, tmp_path)
    res = U.run_update("b" * 40)
    assert res.ok is True
    assert res.rolled_back is False
    assert res.attempted_sha == "b" * 40
    assert res.previous_sha == "a" * 40
    assert res.method == "uv"
    assert calls[0][:3] == ["uv", "tool", "install"]
    assert f"git+{U.REPO_URL[:-4]}@{'b' * 40}" in " ".join(calls[0])


def test_run_update_reports_installer_failure(monkeypatch, tmp_path):
    """A non-zero installer exit is a failed transaction, never a success:
    reporting ok=True here would mark the update done (and, via the launchagent
    flow, write "current" reconnect state) for a package that did not install."""
    _stub(monkeypatch, tmp_path, installer_exit=1)
    res = U.run_update("b" * 40)
    assert res.ok is False
    assert res.exit_status == 1
    assert "exited 1" in (res.error or "")


def test_run_update_rolls_back_on_mismatch(monkeypatch, tmp_path):
    calls = _stub(monkeypatch, tmp_path, verify=False)
    res = U.run_update("b" * 40)
    assert res.ok is False
    assert res.rolled_back is True          # uv rollback reinstalls previous SHA
    assert calls[-1][:3] == ["uv", "tool", "install"]
    assert "a" * 40 in " ".join(calls[-1])  # reinstalled the previous SHA


def test_run_update_brew_prints_recovery_no_rollback(monkeypatch, tmp_path):
    _stub(monkeypatch, tmp_path, method="brew", verify=False)
    res = U.run_update("b" * 40)
    assert res.ok is False
    assert res.rolled_back is False         # brew rollback unsupported
    assert "brew" in (res.error or "").lower()


def test_run_update_refuses_dev(monkeypatch, tmp_path):
    _stub(monkeypatch, tmp_path, method="dev")
    res = U.run_update("b" * 40)
    assert res.ok is False
    assert "dev" in (res.error or "").lower() or "unknown" in (res.error or "").lower()


def test_run_update_rejects_concurrent(monkeypatch, tmp_path):
    calls = _stub(monkeypatch, tmp_path)
    fd = U._acquire_lock()
    try:
        res = U.run_update("b" * 40)
        assert res.ok is False
        assert "in progress" in (res.error or "").lower()
        assert calls == []          # installer must never run on the held-lock path
    finally:
        U._release_lock(fd)


def test_run_update_uv_no_previous_sha_message_not_brew(monkeypatch, tmp_path):
    monkeypatch.setattr(U, "_update_dir", lambda: tmp_path)
    monkeypatch.setattr(U, "install_method", lambda: "uv")
    monkeypatch.setattr(U, "installed_sha", lambda: None)
    calls = []
    def fake_installer(cmd, env, log_path):
        calls.append(cmd)
        return 0
    monkeypatch.setattr(U, "_run_installer", fake_installer)
    monkeypatch.setattr(U, "_verify_fresh_pid", lambda sha: False)
    res = U.run_update("b" * 40)
    assert res.ok is False
    assert res.rolled_back is False
    assert res.previous_sha is None
    assert "brew" not in (res.error or "").lower()
    assert "uv" in (res.error or "").lower()
    assert len(calls) == 1  # no rollback attempted -- nothing to roll back to


def test_run_update_returns_failed_result_when_installer_binary_is_absent(
        monkeypatch, tmp_path):
    """`uv`/`brew` absent makes `subprocess.run` raise FileNotFoundError (an
    OSError). run_update is the transaction boundary: it must catch it and
    return ok=False, never let it propagate -- or the launchagent flow skips its
    reconnect-state write and the endpoint 500s instead of returning JSON."""
    monkeypatch.setattr(U, "_update_dir", lambda: tmp_path)
    monkeypatch.setattr(U, "install_method", lambda: "uv")
    monkeypatch.setattr(U, "installed_sha", lambda: "a" * 40)

    def boom(cmd, env, log_path):
        raise FileNotFoundError(2, "No such file or directory", "uv")

    monkeypatch.setattr(U, "_run_installer", boom)
    res = U.run_update("b" * 40)  # must NOT raise
    assert res.ok is False
    assert res.error and "uv" in res.error
    # The lock must have been released -- a second attempt is not refused.
    res2 = U.run_update("b" * 40)
    assert res2.ok is False


def test_run_update_uv_rollback_failure_message(monkeypatch, tmp_path):
    monkeypatch.setattr(U, "_update_dir", lambda: tmp_path)
    monkeypatch.setattr(U, "install_method", lambda: "uv")
    monkeypatch.setattr(U, "installed_sha", lambda: "a" * 40)
    calls = []
    def fake_installer(cmd, env, log_path):
        calls.append(cmd)
        # first call installs the target (succeeds); second call is the
        # rollback reinstall of the previous SHA, which fails.
        return 0 if len(calls) == 1 else 7
    monkeypatch.setattr(U, "_run_installer", fake_installer)
    monkeypatch.setattr(U, "_verify_fresh_pid", lambda sha: False)
    res = U.run_update("b" * 40)
    assert res.ok is False
    assert res.rolled_back is False        # the rollback attempt itself failed
    assert "7" in (res.error or "")
    assert "fail" in (res.error or "").lower()


def test_brew_install_of_a_newer_head_than_the_one_offered_is_a_success(
    monkeypatch, tmp_path
):
    """`brew upgrade --fetch-HEAD` names no sha, so it installs HEAD as it is
    NOW -- which is not necessarily the sha the check resolved and the UI
    offered. Verifying against the offered sha reported a working, newer install
    as a failure, and told the user brew rollback was unsupported.

    A resolves at check time, B by the time the button is clicked; brew installs
    B; the result must be ok, must name B, and must say the two differ.
    """
    offered, actual = "a" * 40, "b" * 40
    _stub(monkeypatch, tmp_path, method="brew", verify=False)
    monkeypatch.setattr(U, "resolve_remote_sha", lambda *a, **k: actual)
    monkeypatch.setattr(U, "_verify_fresh_pid", lambda sha: sha == actual)

    res = U.run_update(offered)

    assert res.ok is True, res.error
    assert res.attempted_sha == actual
    assert actual[:12] in (res.note or "") and offered[:12] in (res.note or "")


def test_a_brew_resolve_failure_still_verifies_against_the_offered_sha(
    monkeypatch, tmp_path
):
    """None from the resolver means "no better answer", not "install anything"."""
    _stub(monkeypatch, tmp_path, method="brew", verify=True)
    seen = []
    monkeypatch.setattr(U, "_verify_fresh_pid", lambda sha: seen.append(sha) or True)

    res = U.run_update("c" * 40)

    assert res.ok is True
    assert seen == ["c" * 40]
    assert res.note is None
