import hashlib
import hmac
import secrets
import time

SESSION_SEC = 12 * 3600
LOCK_AFTER, LOCK_SEC = 5, 300
ROLES = ("admin", "reviewer")
_fails = {}  # shortcut: 로그인 실패 횟수를 메모리에 둠, 서버 여러 대로 늘리면 DB로 옮김


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex() + "$" + hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def check_pw(pw, stored):
    salt, _, _ = stored.partition("$")
    return hmac.compare_digest(hash_pw(pw, bytes.fromhex(salt)), stored)


def create_user(st, username, pw, slack_id, role):
    if role not in ROLES or len(pw) < 8:
        raise ValueError("역할은 admin/reviewer, 비밀번호는 8자 이상")
    st.q("INSERT INTO users (username, pw, slack_id, role, created) VALUES (?, ?, ?, ?, ?)",
         (username, hash_pw(pw), slack_id, role, time.time()))


def login(st, username, pw):
    n, until = _fails.get(username, (0, 0))
    if until > time.time():
        return None, "로그인 시도가 너무 많아요. 5분 뒤 다시 시도하세요."
    rows = st.q("SELECT * FROM users WHERE username=?", (username,))
    # 없는 아이디도 해시를 계산해 응답 시간으로 계정 존재 여부가 드러나지 않게 함
    if rows:
        ok = check_pw(pw, rows[0]["pw"])
    else:
        hash_pw(pw)
        ok = False
    if not ok:
        n += 1
        _fails[username] = (0, time.time() + LOCK_SEC) if n >= LOCK_AFTER else (n, 0)
        return None, "아이디 또는 비밀번호가 맞지 않아요."
    _fails.pop(username, None)
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    st.q("DELETE FROM sessions WHERE expires<?", (time.time(),))
    st.q("INSERT INTO sessions VALUES (?, ?, ?, ?)", (token, rows[0]["id"], csrf, time.time() + SESSION_SEC))
    return token, None


def session_user(st, token):
    if not token:
        return None
    rows = st.q("SELECT u.id, u.username, u.slack_id, u.role, s.csrf FROM sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.token=? AND s.expires>?", (token, time.time()))
    return dict(rows[0]) if rows else None


def logout(st, token):
    st.q("DELETE FROM sessions WHERE token=?", (token,))


if __name__ == "__main__":
    import os
    import tempfile
    from storage.database import Store
    st = Store(os.path.join(tempfile.mkdtemp(), "a.db"))
    create_user(st, "kim", "password123", "U1", "reviewer")
    assert login(st, "kim", "wrong")[0] is None
    tok, _ = login(st, "kim", "password123")
    assert session_user(st, tok)["username"] == "kim"
    for _ in range(5):
        login(st, "lee", "x")
    assert "너무 많아요" in login(st, "lee", "x")[1]
    logout(st, tok)
    assert session_user(st, tok) is None
    print("auth ok")
