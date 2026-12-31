"""Login gate: redirect after login (QA-07) and logout (QA-06). No network beyond 127.0.0.1."""
from __future__ import annotations

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "deploy" / "linux" / "auth" / "lebprime_auth.py"
CFG = {"username": "qa", "session_secret": "ab" * 32, "session_version": 1}


def _gate(folder, monkeypatch):
    monkeypatch.setenv("LEBPRIME_AUTH_CONFIG", str(folder / "auth.json"))
    monkeypatch.setenv("LEBPRIME_AUTH_REVOKED", str(folder / "state" / "auth-revoked.json"))
    spec = importlib.util.spec_from_file_location("website_qa_gate", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gate(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "auth.json").write_text(json.dumps(CFG))
    return _gate(tmp_path, monkeypatch)


@pytest.mark.parametrize("url", ["/\\evil.com", "/\\/evil.com", "//evil.com", "/\t/evil.com", "/\n/evil.com", " //evil.com", "https://evil.com", "\\\\evil.com", "/auth/logout", ""])
def test_login_never_leads_to_another_site(gate, url):
    assert gate.safe_next(url) == "/"


@pytest.mark.parametrize("url", ["/", "/research", "/?tab=risk&x=1", "/chart?symbol=XAUUSD#a"])
def test_own_pages_still_work_after_login(gate, url):
    assert gate.safe_next(url) == url


def _call(port, method, path, token):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers={"Cookie": f"lp_session={token}"})
    opener = urllib.request.build_opener(type("NoRedirect", (urllib.request.HTTPRedirectHandler,), {"redirect_request": lambda *_: None}))
    try:
        return opener.open(request, timeout=10).status
    except urllib.error.HTTPError as error:
        return error.code


def test_logout_ends_the_session_also_after_a_restart_and_leaves_others(gate, tmp_path, monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), gate.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        mine = gate.make_session(CFG, "qa")
        monkeypatch.setattr(gate, "SESSION_SECONDS", gate.SESSION_SECONDS - 5)
        other = gate.make_session(CFG, "qa")
        assert (_call(port, "GET", "/auth/verify", mine), _call(port, "GET", "/auth/verify", other)) == (200, 200)
        assert _call(port, "POST", "/auth/logout", mine) == 303
        assert (_call(port, "GET", "/auth/verify", mine), _call(port, "GET", "/auth/verify", other)) == (401, 200)
        assert _call(port, "POST", "/auth/logout", "made.up") == 303 and len(gate.REVOKED.until) == 1
    finally:
        server.shutdown()
        server.server_close()
    again = _gate(tmp_path, monkeypatch)
    assert not again.session_ok(CFG, mine) and again.session_ok(CFG, other)
    assert mine not in (tmp_path / "state" / "auth-revoked.json").read_text()


def test_logout_works_when_nothing_can_be_written(tmp_path, monkeypatch):
    (tmp_path / "auth.json").write_text(json.dumps(CFG))
    gate = _gate(tmp_path, monkeypatch)  # the state folder does not exist
    token = gate.make_session(CFG, "qa")
    gate.REVOKED.add(token)
    assert not gate.session_ok(CFG, token)
