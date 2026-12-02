import argparse
import getpass
import os
import sys
import tomllib


# 관리 웹 계정 관리: python tools/create_user.py create-user kim --slack U0123 --role admin
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 프로젝트 폴더(bug_service)
sys.path.insert(0, BASE)
from storage.database import Store  # noqa: E402
from web import auth  # noqa: E402
CFG = tomllib.load(open(os.getenv("BUG_CONFIG", os.path.join(BASE, "config.toml")), "rb"))

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user")
    c.add_argument("username")
    c.add_argument("--slack", default="", help="Slack 멤버 ID (처리 기록과 Slack 카드에 표시)")
    c.add_argument("--role", choices=auth.ROLES, default="reviewer")
    sub.add_parser("list-users")
    a = ap.parse_args()
    st = Store(os.path.join(BASE, CFG["storage"]["db"]))
    if a.cmd == "create-user":
        pw = getpass.getpass("비밀번호(8자 이상): ")
        if pw != getpass.getpass("비밀번호 확인: "):
            raise SystemExit("비밀번호가 서로 달라요.")
        auth.create_user(st, a.username, pw, a.slack, a.role)
        print(f"{a.username} ({a.role}) 계정을 만들었어요.")
    else:
        for r in st.q("SELECT username, slack_id, role FROM users ORDER BY id"):
            print(r["username"], r["slack_id"] or "-", r["role"])
