import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

# 실제 Slack 없이 서명된 가짜 이벤트를 HTTP로 보내 끝에서 끝까지 시험 (LLM은 실제 Haiku 호출)
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
SECRET = "sim-secret"
os.environ["SLACK_SIGNING_SECRET"] = SECRET

import uvicorn  # noqa: E402

from bot import slack_bot  # noqa: E402
from connectors.api_clients import FakeSlack  # noqa: E402
from storage.database import Store  # noqa: E402

PORT = 8211
CFG = tomllib.load(open(os.path.join(BASE, "config.toml"), "rb"))
CFG["slack"].update(channels=["CBUG", "CDEV"], triage_channel="CTRI")
CFG["analysis"].update(debounce_sec=3, history_interval_sec=0)
# 실제 Jira에 시험 이슈가 생기지 않도록 모의 Jira와 더미 이슈로 고정
CFG["jira"]["mode"] = "mock"
CFG["issues"]["source"] = "dummy"
HISTORY = {("CBUG", "100.0006"): [{"ts": "100.0006", "user": "UOLD", "text": "안드로이드 14, 앱 3.4.1에서 사진 첨부하면 앱이 꺼져요"}]}
RESULTS = []


def send(path, body, ctype="application/json", secret=SECRET, ts=None):
    raw = body.encode() if isinstance(body, str) else body
    ts = str(ts or int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=raw, headers={
        "Content-Type": ctype, "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig})
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode(), time.perf_counter() - t
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), time.perf_counter() - t


n = [0]


def event(ev, event_id=None):
    n[0] += 1
    return send("/slack/events", json.dumps({"type": "event_callback", "event_id": event_id or f"Ev{n[0]}", "event": ev}))


def msg(ch, ts, user, text, thread=None, mention=False, **kw):
    e = {"type": "message", "channel": ch, "ts": ts, "user": user, "text": (f"<@UBOT> " if mention else "") + text,
         "channel_type": "im" if ch.startswith("D") else "channel", **kw}
    if thread:
        e["thread_ts"] = thread
    return e


def button(action, value, user):
    p = {"type": "block_actions", "user": {"id": user}, "channel": {"id": "CBUG"}, "trigger_id": "T1", "actions": [{"action_id": action, "value": value}]}
    return send("/slack/interactive", "payload=" + urllib.parse.quote(json.dumps(p)), "application/x-www-form-urlencoded")


def command(cmd, text, channel="CBUG", user="UKIM"):
    return send("/slack/commands", urllib.parse.urlencode({"command": cmd, "text": text, "channel_id": channel, "user_id": user, "trigger_id": "T1"}),
                "application/x-www-form-urlencoded")


def idle(timeout=120):
    st = slack_bot.S["store"]
    end = time.time() + timeout
    while time.time() < end:
        busy = st.q("SELECT COUNT(*) FROM reports WHERE status IN ('queued','analyzing','registering')")[0][0]
        if st.pending_jobs() == 0 and busy == 0:
            return True
        time.sleep(0.5)
    return False


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'통과' if cond else '실패'}] {name} {detail}")


def rep(ch, root):
    return slack_bot.S["store"].report_by_thread(ch, root)


def linked_ids(r):
    return {l["id"] for l in r["result"]["link"]["linked"]} if r and r["result"] else set()


def card_of(r):
    fake = slack_bot.S["slack"]
    texts = [json.dumps(p.get("blocks", p.get("text")), ensure_ascii=False) for m, p in fake.calls
             if m in ("chat.postMessage", "chat.update") and (p.get("ts") == r["card_ts"] or (m == "chat.postMessage" and p.get("thread_ts") == r["root_ts"]))]
    return texts[-1] if texts else ""


def main():
    db = os.path.join(tempfile.mkdtemp(), "sim.sqlite3")
    fake = FakeSlack(HISTORY)
    slack_bot.init(CFG, slack=fake, store=Store(db))
    threading.Thread(target=uvicorn.run, args=(slack_bot.app,), kwargs={"port": PORT, "log_level": "warning"}, daemon=True).start()
    time.sleep(1.5)
    st = slack_bot.S["store"]

    # 1. 보안·프로토콜
    code, body, _ = send("/slack/events", json.dumps({"type": "url_verification", "challenge": "abc"}))
    check("url_verification", code == 200 and "abc" in body)
    check("잘못된 서명 거부", send("/slack/events", "{}", secret="wrong")[0] == 401)
    check("5분 지난 요청 거부", send("/slack/events", "{}", ts=int(time.time()) - 400)[0] == 401)

    # 2. 접수 경로 (동시에 여러 건)
    times = []
    e1 = msg("CBUG", "100.0001", "UKIM", "아이폰 iOS 17, 앱 3.3.1에서 로그인 버튼을 누르면 바로 앱이 꺼져요.", mention=True)
    times.append(event(e1)[2])
    times.append(event({**e1, "type": "app_mention"})[2])  # Slack은 멘션 메시지를 message와 app_mention 두 번 보냄
    times.append(event({**e1, "type": "app_mention"}, event_id="Ev2")[2])  # 같은 event_id 재시도
    times.append(event(msg("CBUG", "100.0002", "ULEE", "첨부파일 올리면 실패해요."))[2])
    times.append(event({"type": "reaction_added", "user": "UPARK", "reaction": "ticket", "item": {"type": "message", "channel": "CBUG", "ts": "100.0002"}, "item_user": "ULEE"})[2])
    times.append(event({"type": "reaction_added", "user": "UPARK", "reaction": "ticket", "item": {"type": "message", "channel": "CBUG", "ts": "100.0006"}, "item_user": "UOLD"})[2])
    event(msg("CBUG", "100.0003", "UCHO", "로그인하면 앱이 꺼져요"))
    event(msg("CBUG", "100.0004", "UYUN", "저도요. 아이폰이고 앱 3.3.1이에요", thread="100.0003"))
    event({**msg("CBUG", "100.0005", "UCHO", "확인 부탁드려요", thread="100.0003", mention=True), "type": "app_mention"})
    event(msg("DKIM", "200.0001", "UKIM", "연락처 010-1234-5678, kim@corp.co.kr 사번 A12345. 윈도우 11 앱 3.4.2에서 엑셀 내보내기하면 한글이 깨져요"))
    event(msg("CBUG", "100.0007", "UBOTX", "배포 완료", bot_id="B1"))
    event(msg("COTHER", "100.0008", "UKIM", "<@UBOT> 앱이 꺼져요", mention=False) | {"type": "app_mention"})
    times.append(command("/bug", "맥에서 다크 모드 쓰면 결재 화면 글씨가 안 보여요. 3.5.0 베타예요.")[2])
    command("/bug", "")
    view = {"type": "view_submission", "user": {"id": "UHAN"}, "view": {"private_metadata": "CDEV", "state": {"values": {"report": {"text": {"value": "결재선 저장은 어떻게 하나요?"}}}}}}
    send("/slack/interactive", "payload=" + urllib.parse.quote(json.dumps(view)), "application/x-www-form-urlencoded")
    check("모든 수신 응답 3초 이내", max(times) < 3, f"최대 {max(times):.2f}초")
    t0 = time.time()
    check("분석 완료", idle(), f"{time.time() - t0:.0f}초")

    r1 = rep("CBUG", "100.0001")
    check("멘션 중복 이벤트 → 제보 1건", st.q("SELECT COUNT(*) FROM reports WHERE root_ts='100.0001'")[0][0] == 1 and r1["rounds"] == 1)
    check("iOS 로그인 크래시 → BUG-101 업데이트 안내", "BUG-101" in linked_ids(r1) and "업데이트" in r1["result"]["action"], r1["result"]["action"])
    posts = [p for m, p in fake.calls if m == "chat.postMessage" and p.get("thread_ts") == "100.0001"]
    check("결과 카드는 스레드에 메시지 1개(이후 수정)", len(posts) == 1)
    r2 = rep("CBUG", "100.0002")
    check("🎫 반응 → 메시지 작성자를 제보자로", r2 and r2["user"] == "ULEE")
    qs = slack_bot.top_questions(r2["result"], 2)
    check("부족 정보 질문 최대 2개", 0 < len(qs) <= 2, str(qs))
    r6 = rep("CBUG", "100.0006")
    check("봇 초대 전 메시지 → 기록 API로 본문 확보", r6 and "BUG-108" in linked_ids(r6) and any(m == "conversations.replies" for m, _ in fake.calls), str(linked_ids(r6)))
    r3 = rep("CBUG", "100.0003")
    check("스레드 맥락(동료 답글) 반영", r3 and r3["result"]["ext"]["app_version"] and "BUG-101" in linked_ids(r3), f"버전={r3['result']['ext']['app_version'] if r3 else None}")
    rd = rep("DKIM", "200.0001")
    check("개인정보 마스킹 후 분석", rd and "010-" not in rd["result"]["masked"] and "kim@" not in rd["result"]["masked"] and "A12345" not in rd["result"]["masked"],
          f"{rd['result']['pii'] if rd else ''}")
    check("봇 메시지·허용 안 된 채널 무시", not rep("CBUG", "100.0007") and not rep("COTHER", "100.0008"))
    rows = st.q("SELECT channel, root_ts FROM reports WHERE channel='CBUG' AND text LIKE '%다크 모드%'")
    rc = rep(*rows[0]) if rows else None
    check("/bug 텍스트 접수 → BUG-104 미출시", rc and "BUG-104" in linked_ids(rc), str(linked_ids(rc)))
    check("/bug 빈 입력 → 입력 창 열기", any(m == "views.open" for m, _ in fake.calls))
    rows = st.q("SELECT channel, root_ts FROM reports WHERE channel='CDEV'")
    rv = rep(*rows[0]) if rows else None
    check("입력 창 제출 → 문의 분류", rv and rv["result"]["label"] == "문의", rv["result"]["label"] if rv else "")

    # 3. 답글 보완 → 묶어서 한 번만 다시 분석
    event(msg("CBUG", "100.0010", "ULEE", "윈도우 11이에요", thread="100.0002"))
    time.sleep(1)
    event(msg("CBUG", "100.0011", "ULEE", "앱은 3.4.2이고 60MB 파일이에요", thread="100.0002"))
    time.sleep(CFG["analysis"]["debounce_sec"] + 0.5)
    idle()
    r2b = rep("CBUG", "100.0002")
    v = " ".join(l["verdict"] for l in r2b["result"]["link"]["linked"])
    check("연속 답글 2개 → 재분석 1회", r2b["rounds"] == 2, f"rounds={r2b['rounds']}")
    check("보완 후 판정 변경(버전 반영)", "버전 확인 필요" not in v and r2b["result"]["ext"]["app_version"], v)

    # 4. 처리는 관리 웹에서만 (웹이 부르는 st.request_action과 같은 경로)
    blocks = [b for m, p in fake.calls if m in ("chat.postMessage", "chat.update") for b in p.get("blocks", [])]
    check("Slack 카드에 처리 버튼 없음", blocks and not any(b["type"] == "actions" for b in blocks))
    button("jira_new", str(r1["id"]), "UADMIN")
    time.sleep(0.5)
    check("예전 카드 버튼 → 처리 안 하고 관리 웹 안내", rep("CBUG", "100.0001")["status"] == "review"
          and any(m == "chat.postEphemeral" and "관리 웹" in p.get("text", "") for m, p in fake.calls))
    web = lambda rid, action, arg="": st.request_action(rid, action, "UADMIN", arg, "웹")  # noqa: E731
    ths = [threading.Thread(target=web, args=(r1["id"], "jira_new")) for _ in range(3)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    idle()
    r1 = rep("CBUG", "100.0001")
    nj = st.q("SELECT COUNT(*) FROM jira_issues")[0][0]
    check("웹 등록 3번 동시 요청 → Jira 1건", nj == 1 and r1["status"] == "registered", f"jira={nj} key={r1['jira_key']}")
    fields = json.loads(st.q("SELECT fields FROM jira_issues")[0][0])
    check("Jira 필드(유형·우선순위·라벨·마스킹 본문)", fields["issuetype"]["name"] == CFG["jira"]["issue_types"]["버그"] and fields["priority"]["name"] and "slack-intake" in fields["labels"], fields["summary"])
    check("제보자에게 등록 알림", any(m == "chat.postMessage" and "<@UKIM>" in p.get("text", "") and r1["jira_key"] in p.get("text", "") for m, p in fake.calls))
    slack_bot.S["jira"].resolve(r1["jira_key"], "완료", "3.5.0")
    slack_bot.check_resolved()
    slack_bot.check_resolved()
    done = [p for m, p in fake.calls if m == "chat.postMessage" and "해결됐어요" in p.get("text", "")]
    check("Jira에서 완료 → 제보 스레드에 해결 알림 1번", len(done) == 1 and done[0]["thread_ts"] == r1["root_ts"] and "<@UKIM>" in done[0]["text"]
          and "3.5.0" in done[0]["text"] and rep("CBUG", "100.0001")["resolved_at"], done[0]["text"] if done else "알림 없음")
    web(r6["id"], "jira_add", "BUG-108")
    slack_bot.check_resolved()
    check("아직 완료 안 된 이슈는 알리지 않음", not rep(r6["channel"], r6["root_ts"])["resolved_at"])
    idle()
    check("기존 이슈에 추가 → 댓글 기록", st.q("SELECT COUNT(*) FROM jira_comments WHERE key='BUG-108'")[0][0] == 1)
    web(rv["id"], "reject", "시험용 반려")
    idle()
    rounds_before = rep("CDEV", rv["root_ts"])["rounds"]
    event(msg("CDEV", "300.0001", "UHAN", "추가로 궁금한게 있어요", thread=rv["root_ts"]))
    time.sleep(CFG["analysis"]["debounce_sec"] + 0.5)
    idle()
    rv2 = rep("CDEV", rv["root_ts"])
    check("반려 후 답글 → 재분석 안 함", rv2["status"] == "rejected" and rv2["rounds"] == rounds_before)
    check("감사 로그(접수·분석·등록)", {"접수", "분석", "jira_new", "Jira 완료"} <= {a["action"] for a in st.audits(r1["id"])})

    # 5. LLM 장애 → 원문 보존, 관리 웹에서 다시 분석
    class Broken:
        class messages:
            @staticmethod
            def create(**kw):
                raise RuntimeError("LLM down")
    good, slack_bot.S["llm"] = slack_bot.S["llm"], Broken()
    event(msg("CBUG", "100.0020", "UKIM", "윈도우 11 앱 3.4.2 화상회의 화면 공유하면 멈춰요", mention=True) | {"type": "app_mention"})
    idle()
    rf = rep("CBUG", "100.0020")
    check("LLM 장애 → 원문 보존·분석 실패 상태", rf["status"] == "analysis_failed" and "화상회의" in rf["text"])
    slack_bot.S["llm"] = good
    web(rf["id"], "retry")
    idle()
    rf = rep("CBUG", "100.0020")
    check("다시 분석 요청 → 복구", rf["status"] == "review" and "BUG-107" in linked_ids(rf), str(linked_ids(rf)))

    # 6. 재시작 복구: 분석 중에 서버가 꺼진 상황 재현
    rr = st.create_report("CBUG", "100.0030", "UKIM", "")
    st.save_message("CBUG", "100.0030", None, "UKIM", "안드로이드 앱 3.4.2인데 푸시 알림이 30분씩 늦게 와요")
    st.update(rr["id"], status="analyzing")
    slack_bot.recover()
    idle()
    rr = rep("CBUG", "100.0030")
    check("재시작 복구 → 멈춘 제보 재분석", rr["status"] == "review" and rr["rounds"] == 1, str(linked_ids(rr)))

    # 7. 담당자 채널 알림, 답변 독촉·자동 종료, 처리 기한
    tri = [p["text"] for m, p in fake.calls if m == "chat.postMessage" and p.get("channel") == "CTRI"]
    new = [t for t in tri if "새 제보" in t]
    ids = [t.split("#")[1].split(" ")[0] for t in new]
    check("새 제보 → 담당자 채널에 요약·관리 웹 링크", new and "view=report&id=" in new[0] and "P" in new[0], new[0] if new else "알림 없음")
    check("재분석은 새 제보 알림을 다시 보내지 않음", len(ids) == len(set(ids)), str(ids))
    event(msg("CTRI", "900.0001", "UKIM", "담당자 채널에서 봇을 불러도", mention=True) | {"type": "app_mention"})
    idle()
    check("담당자 채널 메시지는 제보로 접수하지 않음", not rep("CTRI", "900.0001"))

    now = time.time()
    res = rf["result"]
    res["missing"], res["score"]["completeness"] = ["어떤 메뉴에서 생겼나요?"], 20
    st.update(rf["id"], result=res, rounds=1, last_reply_at=0, reminded=0, analyzed_at=now - 49 * 3600)
    slack_bot.check_stale()
    slack_bot.check_stale()
    rem = [p for m, p in fake.calls if m == "chat.postMessage" and "확인이 더 필요해요" in p.get("text", "")]
    check("답이 없으면 한 번만 다시 물음(닫힐 수 있다고 안내)", len(rem) == 1 and rem[0]["thread_ts"] == rf["root_ts"] and "7일" in rem[0]["text"],
          rem[0]["text"] if rem else "독촉 없음")
    st.update(rf["id"], analyzed_at=now - 48 * 3600 - 7 * 86400 - 10)
    slack_bot.check_stale()
    idle()
    rf = rep("CBUG", "100.0020")
    texts = [p.get("text", "") + json.dumps(p.get("blocks", ""), ensure_ascii=False) for m, p in fake.calls if m in ("chat.update", "chat.postMessage")]
    check("독촉 후에도 답이 없고 정보가 부족하면 자동 종료", rf["status"] == "rejected" and any("봇이 자동으로 닫았어요" in t for t in texts))

    st.update(rr["id"], created=now - 200 * 3600, sla_warned=0)
    slack_bot.check_sla()
    slack_bot.check_sla()
    late = [p["text"] for m, p in fake.calls if m == "chat.postMessage" and p.get("channel") == "CTRI" and "처리 기한" in p.get("text", "")]
    check("처리 기한을 넘기면 담당자 채널에 한 번 경고", len(late) == 1 and f"#{rr['id']}" in late[0], late[0] if late else "경고 없음")

    code, body, _ = command("/bug-admin", "check")
    check("/bug-admin 점검", code == 200 and "분류 담당자 없음" in body, json.loads(body)["text"].replace("\n", " | "))

    done = st.q("SELECT result FROM reports WHERE result IS NOT NULL")
    costs = [json.loads(x[0])["cost_usd"] for x in done]
    secs = [json.loads(x[0])["elapsed_ms"] / 1000 for x in done]
    ok = sum(c for _, c, _ in RESULTS)
    print(f"\n통과 {ok}/{len(RESULTS)} · 분석 {len(done)}건 평균 {sum(secs) / len(secs):.1f}초 · 평균 비용 ${sum(costs) / len(costs):.5f}")


if __name__ == "__main__":
    main()
