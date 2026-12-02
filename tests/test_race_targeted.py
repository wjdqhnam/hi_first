# 노린 경쟁 상황 시험: 봇 작업자를 끄고 작업 실행 순서를 직접 정해 "최악의 순서"를 재현 (LLM 호출 없음)
import copy
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from fastapi.testclient import TestClient  # noqa: E402

from analysis import analyzer  # noqa: E402
from bot import slack_bot  # noqa: E402
from connectors.api_clients import FakeSlack  # noqa: E402
from storage.database import Store  # noqa: E402
from web import admin_server, auth  # noqa: E402

tmp = tempfile.mkdtemp()
st = admin_server.ST["s"] = Store(os.path.join(tmp, "race.db"))
admin_server.CFG["storage"]["db"] = os.path.join(tmp, "race.db")
cfg = copy.deepcopy(admin_server.CFG)
cfg["jira"]["mode"], cfg["issues"]["source"], cfg["slack"]["triage_channel"] = "mock", "dummy", "CTRI"
slack_bot.WORKERS = 0  # 작업은 시험이 직접 꺼내서 원하는 순서로 실행
fake = FakeSlack()
slack_bot.init(cfg, slack=fake, store=st)
auth.create_user(st, "race01", "password123", "UREV", "admin")
cl = TestClient(admin_server.app)
assert cl.post("/api/login", json={"username": "race01", "password": "password123"}).status_code == 200
H = {"X-CSRF-Token": cl.get("/api/me").json()["csrf"]}
RES = {"label": "버그", "masked": "결재 문서를 저장하면 첨부파일이 사라져요", "action": "신규 버그 조사", "missing": [],
       "ext": {"environment": "", "app_version": "", "steps": []}, "cls": {"reasoning": "", "label": "버그", "confidence": "높음"},
       "link": {"reasoning": "", "tools": [], "confidence": "높음", "linked": []},
       "score": {"env": 2, "version": 2, "steps": 2, "result": 2, "evidence": 0, "severity": 1, "scope": 0,
                 "frequency": "언급 없음", "work_impact": "언급 없음", "priority": "P3", "completeness": 80}}
GROUP_OK = cfg["reject"]["group_reasons"][0]
results = []


def new(n):
    out = []
    for i in range(n):
        r = st.create_report("CR", f"{len(results)}.{i}.{id(out)}", f"UR{len(results)}{i}", "x")
        st.update(r["id"], status="review", result=analyzer.reprioritize(copy.deepcopy(RES)), rounds=1)
        out.append(r["id"])
    return out


def jobs():
    # 쌓인 작업을 모두 꺼냄 (실행은 하지 않음)
    out = []
    while (j := st.take_job()):
        out.append(j)
    return out


def run(js):
    for j in js:
        slack_bot.run_job(j)


def drain():
    # 잠시 뒤 다시 하도록 미뤄 둔 작업까지 끝날 때까지 실행
    import time as _t
    end = _t.time() + 15
    while st.pending_jobs() and _t.time() < end:
        js = jobs()
        run(js) if js else _t.sleep(0.2)


def group(a, b, **kw):
    return cl.post(f"/api/reports/{a}/group", json={"target": b, **kw}, headers=H)


def act(rid, action, **kw):
    return cl.post(f"/api/reports/{rid}/action", json={"action": action, **kw}, headers=H)


def case(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"[{'통과' if ok else '실패'}] {name} {detail}")


def issues():
    return st.q("SELECT COUNT(*) FROM jira_issues")[0][0]


# S1. 같은 묶음의 두 제보를 담당자 둘이 거의 동시에 "Jira 신규 등록" → 같은 문제로 Jira 이슈가 2개 생기면 안 됨
a, b = new(2)
group(b, a)
n0 = issues()
r1, r2 = act(a, "jira_new"), act(b, "jira_new")
drain()
keys = {st.report(x)["jira_key"] for x in (a, b)}
case("S1 같은 묶음 동시 신규 등록 → Jira 이슈 1개", issues() - n0 == 1 and len(keys) == 1,
     f"(새 이슈 {issues() - n0}개, 키 {keys}, 응답 {r1.status_code}/{r2.status_code})")

# S2. 대표 등록이 끝나 묶인 제보의 추가 작업이 대기 중일 때 그 제보를 묶음에서 빼면 → 빠진 제보는 Jira에 추가되면 안 됨
a, b = new(2)
group(b, a)
act(a, "jira_new")
run(jobs())  # 대표 등록 → 묶인 b의 추가 작업만 쌓인 상태
pending = jobs()
ru = cl.post(f"/api/reports/{b}/ungroup", headers=H)
run(pending)
drain()
rb = st.report(b)
case("S2 연쇄 추가 대기 중 묶음에서 빼면 → 빼기를 막거나, 빠진 제보는 추가 안 됨",
     ru.status_code == 409 or (rb["status"] != "registered" and not rb["group_id"]), f"(빼기 응답 {ru.status_code}, b 상태 {rb['status']}, 묶음 {rb['group_id']})")

# S3. 묶인 제보가 추가 답변으로 다시 분석 대기 중인데 등록된 묶음에 넣기 → 막아야 함
a, b = new(2)
act(a, "jira_new")
drain()
st.add_job("reanalyze", b, 30)
r = group(b, a, add_to_jira=True)
case("S3 다시 분석 대기 중인 제보를 등록된 묶음에 넣기 → 거절", r.status_code == 409 and st.report(b)["status"] == "review", f"(응답 {r.status_code})")
st.q("UPDATE jobs SET done=1 WHERE report_id=?", (b,))

# S4. 대표를 묶음 반려하는 순간 다른 담당자가 묶인 제보를 신규 등록 → 둘 중 하나만, 상태 꼬임 없음
a, b, c = new(3)
group(b, a), group(c, a)
rb_ = act(b, "jira_new")
rr = act(a, "reject", template=GROUP_OK, with_group=True)
drain()
s = [st.report(x)["status"] for x in (a, b, c)]
case("S4 묶음 반려와 신규 등록이 겹침 → 처리 중 상태로 멈춘 제보 없음", "registering" not in s and "review" not in s[1:2], f"(상태 {s}, 응답 등록 {rb_.status_code}/반려 {rr.status_code})")

# S5. 이미 Jira에서 해결된 이슈의 묶음에 새 제보를 넣기 → 해결된 이슈에 조용히 붙고 바로 '해결됨' 알림만 가면 이상함
a, b = new(2)
act(a, "jira_new")
drain()
key = st.report(a)["jira_key"]
slack_bot.S["jira"].resolve(key)
slack_bot.check_resolved()
r = group(b, a, add_to_jira=True)
detail = r.json().get("detail", "")
drain()
case("S5 이미 해결된 이슈의 묶음에 넣기 → 해결됐다는 사실을 알리거나 막음", r.status_code == 409 or "해결" in detail, f"(응답 {r.status_code} {detail[:40]})")

# S6. 같은 제보에 반려 요청 두 번(더블 클릭) → 반려 알림은 한 번
a = new(1)[0]
c0 = len([1 for m, p in fake.calls if m == "chat.postMessage" and "반려됐어요" in p.get("text", "")])
act(a, "reject", template=cfg["reject"]["reasons"][1]), act(a, "reject", template=cfg["reject"]["reasons"][1])
drain()
c1 = len([1 for m, p in fake.calls if m == "chat.postMessage" and "반려됐어요" in p.get("text", "")])
case("S6 반려 더블 클릭 → 제보자 알림 1번", c1 - c0 == 1, f"({c1 - c0}번)")

# S7. 묶음 반려 중 묶인 제보 하나가 이미 '처리 중'(다른 등록) → 그 제보는 건드리지 않고 나머지만
a, b, c = new(3)
group(b, a), group(c, a)
act(b, "jira_new")  # b는 처리 중 (작업 대기)
rr = act(a, "reject", template=GROUP_OK, with_group=True)
drain()
s = [st.report(x)["status"] for x in (a, b, c)]
case("S7 처리 중인 제보는 묶음 반려에서 제외", s[0] == "rejected" and s[1] == "registered" and s[2] == "rejected", f"(상태 {s})")

# S8. 자동 종료 직전에 담당자가 등록 → 등록이 이기면 닫히지 않음
a = new(1)[0]
res = st.report(a)["result"]
res["missing"], res["score"]["completeness"] = ["질문"], 10
import time  # noqa: E402
st.update(a, result=res, reminded=1, last_reply_at=0, analyzed_at=time.time() - 60 * 86400)
act(a, "jira_new")
slack_bot.check_stale()
drain()
case("S8 등록 요청 직후 자동 종료 검사 → 등록 유지", st.report(a)["status"] == "registered", f"(상태 {st.report(a)['status']})")

# ---------- 더 어려운 경우 ----------
# S9. 웹 확인을 건너뛰는 진짜 동시 요청(두 요청이 서로의 처리 전에 통과) + 작업 순서를 뒤집어 실행 → 그래도 이슈 1개
for order in ("작은 id 먼저", "큰 id 먼저"):
    a, b = new(2)
    group(b, a)
    n0 = issues()
    st.request_action(a, "jira_new", "UREV", "", "웹"), st.request_action(b, "jira_new", "UREV2", "", "웹")
    js = jobs()
    run(js if order == "작은 id 먼저" else js[::-1])
    drain()
    keys = {st.report(x)["jira_key"] for x in (a, b)}
    case(f"S9 웹 확인 없이 동시 신규 등록({order}) → 이슈 1개, 같은 키", issues() - n0 == 1 and len(keys) == 1 and None not in keys, f"(새 이슈 {issues() - n0}, 키 {keys})")

# S10. 서로 다른 이슈로 등록된 두 묶음을 합치기 → 막아야 함 (합치면 어느 이슈로 갈지 임의)
a, b, c = new(3)
act(a, "jira_new"), act(b, "jira_new")
drain()
group(c, a, add_to_jira=True)
drain()
r = group(c, b, add_to_jira=True)
case("S10 서로 다른 이슈로 등록된 묶음 합치기 → 거절", r.status_code == 409, f"(응답 {r.status_code})")

# S11. 연쇄 추가 중 Jira 오류(댓글 실패) → 처리 중으로 멈추지 않고, 실패가 기록되고, 담당자가 다시 처리할 수 있어야 함
a, b = new(2)
group(b, a)
real_add = slack_bot.S["jira"].add_comment
slack_bot.S["jira"].add_comment = lambda key, body: (_ for _ in ()).throw(RuntimeError("Jira 503"))
act(a, "jira_new")
drain()
slack_bot.S["jira"].add_comment = real_add
rb = st.report(b)
failed = any(x["action"] == "Jira 실패" for x in st.audits(b))
case("S11 연쇄 추가 중 Jira 오류 → 멈춤 없이 실패 기록", rb["status"] == "review" and failed, f"(b 상태 {rb['status']}, 실패 기록 {failed})")
r = act(b, "jira_add", issue=st.report(a)["jira_key"])
case("S11b 그 뒤 담당자가 같은 이슈에 다시 추가할 수 있음", r.status_code == 200, f"(응답 {r.status_code} {r.json().get('detail', '')[:50]})")
drain()

# S12. Jira에서 지워진 이슈(404)가 섞여 있어도 다른 묶음 제보자에게 해결 알림은 감
a, b = new(2)
group(b, a)
act(a, "jira_new")
drain()
key = st.report(a)["jira_key"]
x = new(1)[0]
st.update(x, status="registered", jira_key="GONE-1")
slack_bot.S["jira"].resolve(key)
c0 = len([1 for m, p in fake.calls if m == "chat.postMessage" and key in p.get("text", "") and "해결됐어요" in p.get("text", "")])
slack_bot.check_resolved()
c1 = len([1 for m, p in fake.calls if m == "chat.postMessage" and key in p.get("text", "") and "해결됐어요" in p.get("text", "")])
case("S12 지워진 이슈가 섞여도 해결 알림은 묶음 전원에게", c1 - c0 == 2, f"({c1 - c0}명)")

# S13. 등록된 묶음의 대표를 묶음에서 빼기 → 남은 제보로 새 대표, 남은 묶음은 계속 등록 상태로 일관
a, b, c = new(3)
group(b, a), group(c, a)
act(a, "jira_new")
drain()
cl.post(f"/api/reports/{a}/ungroup", headers=H)
mem = st.group_members(b)
case("S13 등록된 묶음 대표 빼기 → 새 대표, 남은 묶음 일관", len(mem) == 2 and {m["status"] for m in mem} == {"registered"} and mem[0]["group_id"] == b, f"({[(m['id'], m['status'], m['group_id']) for m in mem]})")

# S14. API 경계값: 없는 제보, 자기 자신, CSRF 없음, 묶음 없는 제보에 묶음 반려, 등록 안 된 묶음에 add_to_jira
a, b = new(2)
r_none = group(a, 999999)
r_self = group(a, a)
r_csrf = cl.post(f"/api/reports/{a}/group", json={"target": b})
r_solo = act(a, "reject", template=GROUP_OK, with_group=True)
c, d = new(2)
r_plain = group(d, c, add_to_jira=True)
drain()
case("S14 경계값: 없는 제보·자기 자신 400, CSRF 없음 403", r_none.status_code == 400 and r_self.status_code == 400 and r_csrf.status_code == 403,
     f"({r_none.status_code}/{r_self.status_code}/{r_csrf.status_code})")
case("S14b 묶음 없는 제보에 묶음 반려 → 그 제보만 반려", r_solo.status_code == 200 and st.report(a)["status"] == "rejected" and st.report(b)["status"] == "review")
case("S14c 등록 안 된 묶음에 add_to_jira → 그냥 묶기만(Jira 없음)", r_plain.status_code == 200 and st.report(d)["status"] == "review" and st.report(d)["group_id"] == c)

# S15. 반려된 제보를 담당자가 다시 묶음에 넣은 뒤 묶음 등록 → 반려된 제보는 살아나지 않음
a, b = new(2)
act(b, "reject", template=cfg["reject"]["reasons"][1])
drain()
group(b, a)
act(a, "jira_new")
drain()
case("S15 반려된 제보가 묶음 등록으로 되살아나지 않음", st.report(b)["status"] == "rejected", f"(b 상태 {st.report(b)['status']})")

# S16. 첫 제보가 4,000자를 넘는 긴 스레드: 나중 답글(앱 버전)과 캡처 판독 결과가 분석 본문에서 빠지면 안 됨
r = st.create_report("CL", "700.0", "UL", "")
st.save_message("CL", "700.0", None, "UL", "결재 저장하면 첨부가 사라져요. " + "로그를 붙입니다 " * 600)
st.save_message("CL", "700.1", "700.0", "UL", "앱 버전은 3.4.2예요", [{"id": "FCAP", "name": "c.png", "mimetype": "image/png", "size": 10, "url": "u"}])
st.q("INSERT OR REPLACE INTO image_cache VALUES (?, ?, ?)", ("FCAP", "[캡처 내용] 오류 문구: 'E-4031'", "[]"))
seen = []
real_an = analyzer.analyze
analyzer.analyze = lambda client, text, vers: seen.append(text) or (_ for _ in ()).throw(RuntimeError("본문만 확인"))
st.add_job("analyze", r["id"])
drain()
analyzer.analyze = real_an
body = seen[-1] if seen else ""
case("S16 긴 스레드에서도 나중 답글과 캡처 내용이 분석 본문에 들어감", "3.4.2" in body and "E-4031" in body, f"(본문 {len(body)}자, 답글 {'3.4.2' in body}, 캡처 {'E-4031' in body})")

bad = [n for n, ok in results if not ok]
print(f"\n결과: {len(results) - len(bad)}/{len(results)} 통과" + (f" · 실패: {', '.join(n.split()[0] for n in bad)}" if bad else ""))
