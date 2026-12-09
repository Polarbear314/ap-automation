"""Approver accounts: password hashing and policy, authenticator codes, lockout, sessions."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ap.auth import (AuthError, UserStore, check_password, hash_password, password_problem, totp,  # noqa: E402
                     totp_now)

PW = "correct horse battery 42"


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def st(tmp_path):
    clock = Clock()
    s = UserStore("cobalt-ridge", tmp_path / "a.sqlite", clock=clock)
    s.clock_obj = clock
    return s


def test_rfc6238_vector():
    # RFC 6238 test secret "12345678901234567890" (base32 GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ), T=59 -> 94287082 (8 digits)
    assert totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 59 // 30) == "287082"


def test_password_hash_and_policy():
    h = hash_password(PW)
    assert h.startswith("scrypt$") and PW not in h and check_password(PW, h) and not check_password("x" + PW, h)
    assert hash_password(PW) != h  # salted
    assert password_problem("short", "dana") and password_problem("password123", "dana")
    assert password_problem("dana-likes-long-passwords", "dana") and not password_problem(PW, "dana")


def test_login_needs_password_and_fresh_code(st):
    sec = st.add_user("dana", PW)
    code = totp_now(sec, st.clock_obj.t)
    with pytest.raises(AuthError):
        st.login("dana", PW, "123456" if code != "123456" else "654321")
    sid = st.login("dana", PW, code)
    s = st.session(sid)
    assert s.name == "dana" and s.can_decide and len(s.csrf) > 20
    with pytest.raises(AuthError):
        st.login("dana", PW, code)  # same code again: replay refused
    st.clock_obj.t += 30
    st.login("dana", PW, totp_now(sec, st.clock_obj.t))


def test_unknown_user_same_message(st):
    with pytest.raises(AuthError, match="Sign-in failed"):
        st.login("nobody", PW, "123456")


def test_lockout_and_unlock(st):
    sec = st.add_user("dana", PW)
    for _ in range(5):
        with pytest.raises(AuthError):
            st.login("dana", "wrong wrong wrong", totp_now(sec, st.clock_obj.t))
    with pytest.raises(AuthError, match="locked"):
        st.login("dana", PW, totp_now(sec, st.clock_obj.t))
    st.clock_obj.t += 15 * 60 + 1
    st.login("dana", PW, totp_now(sec, st.clock_obj.t))
    assert any(e["event"] == "locked" for e in st.audit_log())


def test_session_idle_and_absolute_timeout(st):
    sec = st.add_user("dana", PW)
    sid = st.login("dana", PW, totp_now(sec, st.clock_obj.t))
    st.clock_obj.t += 29 * 60
    assert st.session(sid)
    st.clock_obj.t += 31 * 60
    assert st.session(sid) is None  # idle too long
    st.clock_obj.t += 30
    sid = st.login("dana", PW, totp_now(sec, st.clock_obj.t))
    for _ in range(25):
        st.clock_obj.t += 29 * 60
        st.session(sid)
    assert st.session(sid) is None  # 12 hours at most, even when active


def test_disable_and_password_reset_end_sessions(st):
    sec = st.add_user("dana", PW)
    sid = st.login("dana", PW, totp_now(sec, st.clock_obj.t))
    st.set_password("dana", PW + "!")
    assert st.session(sid) is None
    st.clock_obj.t += 30
    sid = st.login("dana", PW + "!", totp_now(sec, st.clock_obj.t))
    st.set_active("dana", False)
    assert st.session(sid) is None
    st.clock_obj.t += 30
    with pytest.raises(AuthError):
        st.login("dana", PW + "!", totp_now(sec, st.clock_obj.t))


def test_viewer_role_and_bad_names(st):
    st.add_user("vic", PW, "viewer")
    with pytest.raises(AuthError):
        st.add_user("vic", PW)
    with pytest.raises(AuthError):
        st.add_user("<script>", PW)
    with pytest.raises(AuthError):
        st.add_user("eve", PW, "superuser")


def test_db_file_is_private(st):
    assert oct(st.path.stat().st_mode & 0o777) == "0o600"


def test_public_bind_needs_tls(tmp_path):
    from ap.approve_server import App, make_server
    from ap.approvals import ApprovalStore
    app = App(ApprovalStore("cobalt-ridge", tmp_path / "q.sqlite"), UserStore("cobalt-ridge", tmp_path / "u.sqlite"),
              [tmp_path])
    with pytest.raises(SystemExit, match="tls"):
        make_server(app, port=0, host="0.0.0.0")
