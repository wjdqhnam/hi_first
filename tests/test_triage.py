# A1·A4 시험: 같은 문제 묶기, 묶음 해제, 담당자 수정을 임시 DB로 확인 (LLM 호출 없음)
import copy
import json
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from fastapi.testclient import TestClient  # noqa: E402

from analysis import analyzer  # noqa: E402
from storage.database import Store  # noqa: E402
from web import admin_server, auth  # noqa: E402

tmp = tempfile.mkdtemp()
st = admin_server.ST["s"] = Store(os.path.join(tmp, "t.db"))
admin_server.CFG["storage"]["db"] = os.path.join(tmp, "t.db")
FB = os.path.join(BASE, "data", "feedback.jsonl")
fb_before = open(FB, encoding="utf-8").read() if os.path.exists(FB) else None

BASE_RES = {"label": "버그", "masked": "안드로이드 앱 3.4.2 푸시 알림이 30분씩 늦게 와요", "action": "기존 이슈에 추가", "missing": [],
            "ext": {"environment": "", "app_version": "", "steps": []},
            "cls": {"reasoning": "", "label": "버그", "confidence": "높음"},
            "link": {"reasoning": "", "tools": [], "confidence": "낮음",
                     "linked": [{"id": "BUG-102", "status": "확정", "verdict": "미해결", "title": "푸시 지연"}]},
            "score": {"env": 2, "version": 2, "steps": 1, "result": 2, "evidence": 0, "severity": 1, "scope": 0,
                      "frequency": "언급 없음", "work_impact": "언급 없음", "priority": "P3", "completeness": 70}}

ids = []
for i, (u, text) in enumerate([("U1", None), ("U2", "푸시가 늦게 와요 안드로이드"), ("U3", "전혀 다른 결재 화면 오류"), ("U1", None)]):
    r = st.create_report("C1", f"{i}.0", u, "x")
    res = copy.deepcopy(BASE_RES)
    if text:
        res["masked"] = text
    if i == 2:
        res["link"]["linked"] = []
    st.update(r["id"], status="review", result=analyzer.reprioritize(res))
    ids.append(r["id"])
a, b, c, d = ids

auth.create_user(st, "tester01", "password123", "UT", "admin")
cl = TestClient(admin_server.app)
assert cl.post("/api/login", json={"username": "tester01", "password": "password123"}).status_code == 200
csrf = cl.get("/api/me").json()["csrf"]
H = {"X-CSRF-Token": csrf}


def get(rid):
    return cl.get(f"/api/reports/{rid}").json()


cand = {x["id"] for x in get(a)["candidates"]}
assert b in cand and d in cand and c not in cand, f"같은 알려진 이슈만 후보: {cand}"
assert all(x["grade"] == "추천" for x in get(a)["candidates"] if x["id"] in (b, d)), "같은 알려진 이슈 후보는 추천 등급"
assert get(a)["conf_low"], "이슈 연결 확신도 낮음 → 확인 필요"

assert cl.post(f"/api/reports/{b}/group", json={"target": a}, headers=H).json()["ok"]
assert get(a)["priority"] == "P2" and get(b)["priority"] == "P2", "제보자 2명 → 영향 범위 1 → P2"
assert cl.post(f"/api/reports/{d}/group", json={"target": b}, headers=H).json()["ok"]
g = get(a)
assert len(g["group"]) == 3 and g["group_size"] == 3, g["group"]
assert st.group_users(a) == 2, "같은 사람이 두 번 제보하면 한 명"

assert cl.post(f"/api/reports/{a}/ungroup", headers=H).json()["ok"]
assert get(a)["group"] == [] and get(a)["priority"] == "P3", "대표가 빠지면 원래 우선순위"
assert {m["id"] for m in get(b)["group"]} == {b, d}, "남은 제보끼리 묶음 유지"
assert cl.post(f"/api/reports/{d}/ungroup", headers=H).json()["ok"]
assert get(b)["group"] == [] and get(b)["priority"] == "P3", "한 건만 남으면 묶음 해제"

r = cl.post(f"/api/reports/{c}/override", json={"label": "개선 요청", "priority": "P1", "reason": "x"}, headers=H)
assert r.status_code == 400, "사유 2자 미만 거부"
r = cl.post(f"/api/reports/{c}/override", json={"label": "개선 요청", "priority": "P1", "reason": "임원 보고 건"}, headers=H)
assert r.json()["ok"], r.text
g = get(c)
res = json.loads(g["result"]) if isinstance(g["result"], str) else g["result"]
assert g["label"] == "개선 요청" and g["priority"] == "P1" and g["overridden"], g
assert res["label_model"] == "버그" and res["score"]["priority_model"] == "P3"
assert any(x["action"] == "담당자 수정" for x in g["audit"])
st.update(c, status="rejected")
assert cl.post(f"/api/reports/{c}/override", json={"label": "버그", "priority": "P4", "reason": "다시 고침"}, headers=H).status_code == 409
assert cl.post(f"/api/reports/{a}/group", json={"target": a}, headers=H).status_code == 400, "자기 자신과 묶기 거부"
assert cl.get("/api/reports").json()["reports"][0]["conf_low"], "확인 필요가 목록 위"
st.update(b, created=st.report(b)["created"] - 10 ** 6)
top = cl.get("/api/reports").json()["reports"][0]
assert top["id"] == b and top["overdue"], "처리 기한을 넘긴 제보가 목록 맨 위"

# 묶음 연동: 등록·반려를 묶인 제보에도 적용, 기한 경고는 묶음당 한 번 (봇 작업자가 실제 처리)
import time  # noqa: E402

from bot import slack_bot  # noqa: E402
from connectors.api_clients import FakeSlack  # noqa: E402

cfg = copy.deepcopy(admin_server.CFG)
cfg["jira"]["mode"], cfg["issues"]["source"], cfg["slack"]["triage_channel"] = "mock", "dummy", "CTRI"
fake = FakeSlack()
slack_bot.init(cfg, slack=fake, store=st)


def new(n):
    out = []
    for i in range(n):
        r = st.create_report("C2", f"{time.time()}.{i}", f"UG{len(ids) + i}", "x")
        st.update(r["id"], status="review", result=analyzer.reprioritize(copy.deepcopy(BASE_RES)))
        out.append(r["id"])
    return out


def idle():
    # 작업은 꺼낼 때 완료로 표시되므로, 처리 중인 작업이 후속 작업을 만들 틈을 두고 1초 동안 조용하면 끝난 것으로 봄
    quiet = 0
    for _ in range(400):
        busy = st.pending_jobs() or st.q("SELECT 1 FROM reports WHERE status='registering'")
        quiet = 0 if busy else quiet + 1
        if quiet >= 20:
            return
        time.sleep(0.05)


e1, e2, e3 = new(3)
assert cl.post(f"/api/reports/{e2}/group", json={"target": e1}, headers=H).json()["ok"]
st.request_action(e1, "jira_new", "UT", "", "웹")
idle()
k = st.report(e1)["jira_key"]
assert st.report(e1)["status"] == st.report(e2)["status"] == "registered" and st.report(e2)["jira_key"] == k, "등록하면 묶인 제보도 같은 이슈에 추가"
cands = {c["id"]: c for c in get(e3)["candidates"]}
assert cands.get(e1, {}).get("add_to") == k, f"등록된 묶음 후보는 화면에 추가될 이슈를 미리 보여 줌: {cands.get(e1)}"
rj = cl.post(f"/api/reports/{e3}/group", json={"target": e1}, headers=H)
assert rj.status_code == 409 and k in rj.json()["detail"] and st.report(e3)["status"] == "review", "확인 없이 등록된 묶음에 넣으면 거절"
assert cl.post(f"/api/reports/{e3}/group", json={"target": e1, "add_to_jira": True}, headers=H).json()["ok"]
idle()
assert st.report(e3)["status"] == "registered" and st.report(e3)["jira_key"] == k, "확인하고 묶으면 같은 이슈에 추가"
assert st.q("SELECT COUNT(*) FROM jira_comments WHERE key=?", (k,))[0][0] == 2, "묶인 제보마다 Jira 댓글"
slack_bot.S["jira"].resolve(k)
slack_bot.check_resolved()
done = [p for m, p in fake.calls if m == "chat.postMessage" and "해결됐어요" in p.get("text", "")]
assert len(done) == 3, f"해결 알림은 묶인 제보자 모두에게: {len(done)}"

q1, q2 = new(2)
st.update(q1, status="registering")
rq = cl.post(f"/api/reports/{q2}/group", json={"target": q1, "add_to_jira": True}, headers=H)
assert rq.status_code == 409 and not st.report(q2)["group_id"], "등록 처리 중인 묶음에는 넣지 않음 (끝나면 확인 없이 추가되므로)"
st.update(q1, status="review")

REASONS = admin_server.CFG["reject"]["reasons"]
GROUP_OK = admin_server.CFG["reject"]["group_reasons"][1]
SOLO = next(x for x in REASONS if "정보가 부족" in x)
act = lambda rid, **kw: cl.post(f"/api/reports/{rid}/action", json={"action": "reject", **kw}, headers=H)  # noqa: E731

h1, h2, h3 = new(3)
for x in (h2, h3):
    assert cl.post(f"/api/reports/{x}/group", json={"target": h1}, headers=H).json()["ok"]
assert act(h1, template=SOLO).json()["ok"]
idle()
assert st.report(h1)["status"] == "rejected" and not st.report(h1)["group_id"], "기본 반려는 그 제보만, 묶음에서 빠짐"
assert st.report(h2)["status"] == st.report(h3)["status"] == "review" and st.report(h2)["group_id"] == st.report(h3)["group_id"] == h2, "남은 제보는 새 대표로 검토 대기"
r400 = act(h2, template=SOLO, with_group=True)
assert r400.status_code == 400 and st.report(h2)["status"] == "review", "제보마다 사정이 다른 사유는 묶음 반려 불가"
assert act(h2, template=GROUP_OK, with_group=True).json()["ok"]
idle()
assert st.report(h3)["status"] == "rejected" and any(GROUP_OK in x["detail"] for x in st.audits(h3)), "문제 자체 사유 + 담당자가 고르면 묶음도 같은 사유로 반려"
grades = {c["id"]: c["grade"] for c in get(a)["candidates"]} if get(a)["candidates"] else {}
assert all(g in ("추천", "참고") for g in grades.values()), grades

g1, g2 = new(2)
assert cl.post(f"/api/reports/{g2}/group", json={"target": g1}, headers=H).json()["ok"]
st.q("UPDATE reports SET created=created-1000000 WHERE id IN (?, ?)", (g1, g2))
slack_bot.check_sla()
slack_bot.check_sla()
late = [p["text"] for m, p in fake.calls if m == "chat.postMessage" and p.get("channel") == "CTRI" and "처리 기한" in p["text"]]
assert len([t for t in late if f"#{g1} " in t or f"#{g2} " in t]) == 1 and any("같은 문제 2건" in t for t in late), late

now = time.time()
for x in (g1, g2):
    res = st.report(x)["result"]
    res["missing"], res["score"]["completeness"] = ["어떤 메뉴에서 생겼나요?"], 20
    st.update(x, result=res, rounds=1, last_reply_at=0, reminded=1, analyzed_at=now - 60 * 86400)
slack_bot.check_stale()
idle()
assert st.report(g1)["status"] == "review", "묶인 제보는 한 제보자가 답이 없다고 자동으로 닫지 않음"

# 4번: 문장만 비슷한 후보는 LLM 같은 문제 확인 결과로 추천·참고·숨김 (LLM은 고정 응답으로 대체)
def plain(text):
    r = st.create_report("C3", f"{time.time()}", f"UP{time.time()}", "x")
    res = copy.deepcopy(BASE_RES)
    res["masked"], res["link"]["linked"] = text, []
    st.update(r["id"], status="review", result=analyzer.reprioritize(res))
    return r["id"]


p1, p2 = plain("결재 문서를 저장하면 첨부파일이 사라져요 매번 그래요"), plain("결재 문서를 저장하면 첨부파일이 사라집니다 매번요")
assert [c["grade"] for c in get(p1)["candidates"] if c["id"] == p2] == ["참고"], "확인 전에는 참고"
calls, real_same = [], analyzer.same_problem
for answer, expect in [({"same": False, "confidence": "높음"}, []), ({"same": True, "confidence": "중간"}, ["추천"]), ({"same": True, "confidence": "낮음"}, ["참고"])]:
    analyzer.same_problem = lambda c, a_, b_, u, ans=answer: calls.append(1) or {**ans, "reasoning": "두 제보 모두 저장 시 첨부 소실"}
    st.clear_same(p1)
    slack_bot.same_check(p1)
    n1 = len(calls)
    slack_bot.same_check(p1)
    assert len(calls) == n1, "같은 쌍은 다시 묻지 않음"
    got = [c for c in get(p1)["candidates"] if c["id"] == p2]
    assert [c["grade"] for c in got] == expect, (answer, got)
    assert not got or "첨부 소실" in got[0]["why"], "AI 판단 근거를 화면에 보여 줌"

# 실제로 놓쳤던 경우: 표현이 달라 글자 유사도가 0.07 정도인 같은 문제도 AI 확인 대상이 되어 추천으로 떠야 함
p3, p4 = plain("결재 문서 저장하면 첨부파일이 사라져요. 윈도우 11, 앱 3.4.2이고 매번 그래요."), plain("전자결재에서 저장 버튼 누르고 다시 열어 보면 올려 둔 첨부가 없어져 있어요. 팀원들도 똑같대요.")
asked = []
analyzer.same_problem = lambda c, a_, b_, u: asked.append((a_[:8], b_[:8])) or ({"same": True, "confidence": "높음", "reasoning": "둘 다 결재 저장 후 첨부 소실"}
                                                                           if "전자결재" in b_ or "전자결재" in a_ else {"same": False, "confidence": "낮음", "reasoning": "다름"})
assert not [c for c in get(p4)["candidates"] if c["id"] == p3], "확인 전에는 글자가 달라 화면에 안 보임"
slack_bot.same_check(p4)
got = [c for c in get(p4)["candidates"] if c["id"] == p3]
assert got and got[0]["grade"] == "추천" and "유사도" in got[0]["reason"], f"글자 유사도가 낮은 같은 문제도 AI 확인 후 추천: {got}"
assert len(asked) <= 5, f"AI 확인은 제보당 최대 5번: {len(asked)}"
assert not [c for c in get(p4)["candidates"] if c["grade"] == "참고" and c["sim"] < 0.45], "글자가 다른데 AI도 같다고 안 한 후보는 숨김"
analyzer.same_problem = real_same

# 시험이 남긴 피드백 줄은 되돌림
if fb_before is None:
    os.remove(FB)
else:
    open(FB, "w", encoding="utf-8").write(fb_before)
print("test_triage OK")
