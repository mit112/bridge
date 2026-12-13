import os
import stat

import bridge.update as U
from tests.conftest import fake_launch_fn


def test_token_created_0600_and_stable(monkeypatch, tmp_path):
    monkeypatch.setattr(U, "_update_dir", lambda: tmp_path)
    t1 = U.read_or_create_token()
    assert len(t1) >= 32
    mode = stat.S_IMODE(os.stat(tmp_path / "token").st_mode)
    assert mode == 0o600
    assert U.read_or_create_token() == t1   # stable across calls


def test_token_recreation_tightens_a_loose_file_to_0600(monkeypatch, tmp_path):
    """`os.open(..., 0o600)` only sets the mode when it *creates* the file, so
    recreating over a pre-existing loose file would keep that file world-readable
    unless the explicit `os.chmod` runs. The chmod is what guarantees 0600 in
    every case; dropping it must be measurable here."""
    monkeypatch.setattr(U, "_update_dir", lambda: tmp_path)
    loose = tmp_path / "token"
    loose.write_text("old")
    os.chmod(loose, 0o644)
    # An empty loose file is recreated with a fresh token (the reuse path only
    # returns a non-empty value), tightening the mode on the way.
    loose.write_text("")
    os.chmod(loose, 0o644)

    assert U.read_or_create_token() != "old"
    assert stat.S_IMODE(os.stat(loose).st_mode) == 0o600


def test_no_token_meta_in_panel(tmp_path, monkeypatch):
    """The auth packet deleted the scrapable meta: serving a bearer from an
    unauthenticated page proved nothing, so the update button now rides the
    session cookie and no token reaches any page again."""
    from fastapi.testclient import TestClient
    from bridge.api import create_app
    from bridge.config import load
    from bridge.store import Store
    monkeypatch.setattr(U, "_update_dir", lambda: tmp_path)
    projects = tmp_path / "p"; projects.mkdir()
    cfg = load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "s",
                "claude_projects_dir": projects})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    html = c.get("/").text
    assert 'name="bridge-update-token"' not in html
    store.close()
