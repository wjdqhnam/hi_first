# 묶음 연동 무작위 시험: 묶기·풀기·등록·반려·자동 종료를 무작위 순서로(일부는 동시에) 돌린 뒤 불변 조건을 확인 (LLM 호출 없음)
import copy
import os
import random
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from fastapi.testclient import TestClient  # noqa: E402

from analysis import analyzer  # noqa: E402
from bot import slack_bot  # noqa: E402
from connectors.api_clients import FakeSlack  # noqa: E402
from storage.database import Store  # noqa: E402
from web import admin_server, auth  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 200
SEED = int(sys.argv[2]) if len(sys.argv) > 2 else 1
tmp = tempfile.mkdtemp()
st = admin_server.ST["s"] = Store(os.path.join(tmp, "fuzz.db"))
admin_server.CFG["storage"]["db"] = os.path.join(tmp, "fuzz.db")
cfg = copy.deepcopy(admin_server.CFG)
cfg["jira"]["mode"], cfg["issues"]["source"], cfg["slack"]["triage_channel"] = "mock", "dummy", "CTRI"
fake = FakeSlack()
slack_bot.init(cfg, slack=fake, store=st)
auth.create_user(st, "fuzz01", "password123", "UREV", "admin")
cl = TestClient(admin_server.app)
assert cl.post("/api/login", json={"username": "fuzz01", "password": "password123"}).status_code == 200
H = {"X-CSRF-Token": cl.get("/api/me").json()["csrf"]}
RES = {"label": "버그", "masked": "안드로이드 앱 3.4.2 푸시 알림이 늦게 와요", "action": "신규 버그 조사", "missing": ["어떤 메뉴에서 생겼나요?"],
       "ext": {"environment": "", "app_version": "", "steps": []}, "cls": {"reasoning": "", "label": "버그", "confidence": "높음"},
       "link": {"reasoning": "", "tools": [], "confidence": "높음", "linked": []},
       "score": {"env": 0, "version": 0, "steps": 1, "result": 2, "evidence": 0, "severity": 1, "scope": 0,
                 "frequency": "언급 없음", "work_impact": "언급 없음", "priority": "P3", "completeness": 30}}
REASONS = admin_server.CFG["reject"]["reasons"]
GROUP_REASONS = admin_server.CFG["reject"]["group_reasons"]


def idle():
    # 작업은 꺼낼 때 완료로 표시되므로, 처리 중인 작업이 후속 작업을 만들 틈을 두고 조용해질 때까지 기다림
    quiet = 0
    for _ in range(600):
        busy = st.pending_jobs() or st.q("SELECT 1 FROM reports WHERE status='registering'")
        quiet = 0 if busy else quiet + 1
        if quiet >= 16:
            return
        time.sleep(0.05)
    raise AssertionError("작업이 끝나지 않음")


def members(rid):
    return st.group_members(rid)


def check(cond, msg, ctx):
    if not cond:
        raise AssertionError(f"{msg} | {ctx}")


rng = random.Random(SEED)
stats = {k: 0 for k in ["group", "ungroup", "jira_new", "reject", "stale", "동시", "확인 없이 거절", "묶음 반려", "단독 반려", "묶음 반려 거절"]}
new_ok, human_reasons, t0 = 0, set(), time.time()
for n in range(N):
    ids = []
    for i in range(rng.randint(2, 6)):
        r = st.create_report("CF", f"{n}.{i}", f"UF{n}_{i}", "x")
        st.update(r["id"], status="review", result=analyzer.reprioritize(copy.deepcopy(RES)), analyzed_at=time.time(), rounds=1)
        ids.append(r["id"])
    log = []
    for _ in range(rng.randint(3, 9)):
        op, a, b = rng.choice(["group", "group", "group", "ungroup", "jira_new", "reject", "stale"]), rng.choice(ids), rng.choice(ids)
        stats[op] += 1
        if op == "group" and a != b:
            groups = lambda: {x: st.report(x)["group_id"] for x in ids}  # noqa: E731
            before = groups()
            res = cl.post(f"/api/reports/{a}/group", json={"target": b}, headers=H)
            if res.status_code == 409:
                # 등록된(또는 등록 중인) 묶음은 확인 없이 들어가지 않아야 하고, 묶음 구성이 바뀌면 안 됨 (상태는 봇이 다른 일을 처리하며 바뀔 수 있음)
                stats["확인 없이 거절"] += 1
                check(groups() == before, "확인 없이 거절했는데 묶음이 바뀜", log)
                if rng.random() < 0.5:
                    res = cl.post(f"/api/reports/{a}/group", json={"target": b, "add_to_jira": True}, headers=H)
            check(res.status_code in (200, 409), f"묶기 응답 {res.status_code}", log)
        elif op == "ungroup":
            cl.post(f"/api/reports/{a}/ungroup", headers=H)
        elif op == "jira_new":
            new_ok += st.request_action(a, "jira_new", "UREV", "", "웹")
        elif op == "reject":
            template, with_group = rng.choice(REASONS), rng.random() < 0.5
            res = cl.post(f"/api/reports/{a}/action", json={"action": "reject", "template": template, "with_group": with_group}, headers=H)
            if with_group and template not in GROUP_REASONS:
                stats["묶음 반려 거절"] += 1
                check(res.status_code == 400, "제보마다 사정이 다른 사유인데 묶음 반려가 됨", log)
            elif res.status_code == 200:
                human_reasons.add(template)
                stats["묶음 반려" if with_group else "단독 반려"] += 1
                if not with_group:
                    check(len(members(a)) == 1, "단독 반려인데 묶음에 남음", log)
        elif op == "stale":
            idle()
            alone, before = len(members(a)) == 1, st.report(a)["status"]
            st.update(a, reminded=1, last_reply_at=0, analyzed_at=time.time() - 60 * 86400)
            slack_bot.check_stale()
            idle()
            r = st.report(a)
            # 혼자일 때 닫힌 제보가 나중에 묶음에 들어올 수 있으므로, 이번 조작으로 닫혔는지만 봄
            check(alone or before != "review" or r["status"] != "rejected", "묶인 제보를 자동 종료함", log)
            if alone and before == "review":
                check(r["status"] == "rejected", "혼자이고 정보가 부족한 제보가 자동 종료되지 않음", log)
            st.update(a, analyzed_at=time.time())
        log.append((op, a, b))
        if rng.random() < 0.5:
            idle()
        else:
            stats["동시"] += 1  # 앞 작업이 처리되는 중에 다음 조작을 바로 이어서 함

    idle()
    for rid in ids:
        r = st.report(rid)
        mem = members(rid)
        ctx = (log, [(m["id"], m["status"], m["jira_key"], m["group_id"]) for m in mem])
        check(r["status"] in ("review", "registered", "rejected"), f"멈춘 상태 {r['status']}", ctx)
        if r["status"] == "registered":
            check(st.q("SELECT 1 FROM jira_issues WHERE key=?", (r["jira_key"],)), "없는 Jira 이슈에 연결", ctx)
        if len(mem) > 1 and any(m["status"] == "registered" for m in mem):
            check(all(m["status"] != "review" for m in mem), "등록된 묶음에 검토 대기 제보가 남음", ctx)
        for x in st.audits(rid):
            if x["action"] == "rejected" and "같은 문제 묶음" in x["detail"]:
                check(not any(t in x["detail"] for t in ["자동으로 닫았어요"]), "자동 종료가 묶음으로 퍼짐", ctx)
                check(any(h in x["detail"] for h in human_reasons), "묶음 반려 사유가 담당자 사유와 다름", ctx)
                check(any(g in x["detail"] for g in GROUP_REASONS), "묶음으로 퍼진 반려 사유가 허용 목록 밖", ctx)
    if (n + 1) % 50 == 0:
        print(f"{n + 1}/{N} 시나리오 통과 ({time.time() - t0:.0f}초)")

issues = st.q("SELECT COUNT(*) FROM jira_issues")[0][0]
check(issues == new_ok, f"Jira 신규 이슈 {issues}건 ≠ 신규 등록 요청 성공 {new_ok}건 (연쇄 처리가 이슈를 새로 만들면 안 됨)", "")
adds = st.q("SELECT COUNT(*) FROM audit WHERE action='Jira 완료'")[0][0] - new_ok
comments = st.q("SELECT COUNT(*) FROM jira_comments")[0][0]
check(adds == comments, f"기존 이슈 추가 {adds}건 ≠ Jira 댓글 {comments}건", "")
print(f"test_cascade_fuzz OK · 시나리오 {N}개 · 조작 {stats} · Jira 신규 {issues}건, 묶음으로 추가 {adds}건")
