import base64
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import tomllib

# 실사용 전 과제 점검: 캡처 읽기(실제 Haiku 1회), 담당자 명단 통합, DM 묶기, 실제 Jira 연결(가짜 Jira 서버)
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.environ.update(SLACK_SIGNING_SECRET="x", JIRA_EMAIL="bot@example.com", JIRA_TOKEN="tok123")

from analysis import analyzer  # noqa: E402
from bot import slack_bot  # noqa: E402
from connectors.api_clients import FakeSlack, JiraError  # noqa: E402
from storage.database import OTHER, Store, compose_reason  # noqa: E402
from web import auth  # noqa: E402

RESULTS, JIRA_LOG, ANALYZED = [], [], []
JIRA_PORT = 8222


def check(name, cond, detail=""):
    RESULTS.append(bool(cond))
    print(f"[{'통과' if cond else '실패'}] {name} {detail}")


class FakeJira(http.server.BaseHTTPRequestHandler):
    # Jira Cloud REST v2의 응답 형식을 흉내 냄 (우선순위 칸이 없는 프로젝트처럼 동작)
    def log_message(self, *a):
        pass

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def authed(self):
        return self.headers.get("Authorization") == "Basic " + base64.b64encode(b"bot@example.com:tok123").decode()

    def do_GET(self):
        if not self.authed():
            return self.reply(401, {"errorMessages": ["인증 실패"]})
        if self.path == "/rest/api/2/myself":
            return self.reply(200, {"displayName": "테스트 봇"})
        if self.path == "/rest/api/2/project/BUG":
            return self.reply(200, {"key": "BUG", "issueTypes": [{"name": "Bug"}, {"name": "Task"}, {"name": "Story"}]})
        if self.path.startswith("/rest/api/2/issue/BUG-42?"):
            return self.reply(200, {"fields": {"status": {"name": "완료", "statusCategory": {"key": "done"}}, "fixVersions": [{"name": "3.5.0"}]}})
        self.reply(404, {"errorMessages": ["프로젝트를 찾을 수 없습니다"]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        JIRA_LOG.append((self.path, body))
        if not self.authed():
            return self.reply(401, {"errorMessages": ["인증 실패"]})
        if self.path == "/rest/api/2/issue":
            f = body["fields"]
            if f["project"]["key"] != "BUG":
                return self.reply(400, {"errorMessages": [], "errors": {"project": "valid project is required"}})
            if "priority" in f:
                return self.reply(400, {"errorMessages": [], "errors": {"priority": "Field 'priority' cannot be set. It is not on the appropriate screen, or unknown."}})
            return self.reply(201, {"key": "BUG-42"})
        if self.path.endswith("/comment"):
            return self.reply(201, {"id": "1"})
        self.reply(404, {})


def wait_idle(st, sec=40):
    end = time.time() + sec
    while time.time() < end:
        if st.pending_jobs() == 0 and st.q("SELECT COUNT(*) FROM reports WHERE status IN ('queued','analyzing','registering')")[0][0] == 0:
            return
        time.sleep(0.2)


def main():
    threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", JIRA_PORT), FakeJira).serve_forever, daemon=True).start()
    canned = json.load(open(os.path.join(BASE, "tests", "fixtures", "canned_result.json"), encoding="utf-8"))

    def fake_analyze(client, text, vers):
        ANALYZED.append(text)
        return json.loads(json.dumps(canned))

    analyzer.analyze = fake_analyze  # 분석은 고정 결과로 대신해 비용을 아낌 (캡처 읽기만 실제 호출)
    png = open(os.path.join(BASE, "tests", "fixtures", "capture_error.png"), "rb").read()
    fake = FakeSlack(files={"https://files.slack.test/cap.png": png})
    cfg = tomllib.load(open(os.path.join(BASE, "config.toml"), "rb"))
    cfg["analysis"].update(debounce_sec=1, dm_group_minutes=5)
    cfg["jira"].update(mode="real", base_url=f"http://127.0.0.1:{JIRA_PORT}", project="BUG")
    st = Store(os.path.join(tempfile.mkdtemp(), "ready.sqlite3"))
    slack_bot.init(cfg, slack=fake, store=st)
    ev = lambda i, e: slack_bot.on_events_body({"type": "event_callback", "event_id": i, "event": e})  # noqa: E731

    # 1. 캡처 이미지 읽기
    cap = {"id": "F1", "name": "오류.png", "mimetype": "image/png", "size": len(png), "url_private_download": "https://files.slack.test/cap.png"}
    ev("E1", {"type": "app_mention", "channel": "CBUG", "ts": "1.0", "user": "UKIM", "subtype": "file_share",
              "text": "<@UBOT> 결재 저장하면 이 오류가 떠요", "files": [cap]})
    wait_idle(st)
    sent = ANALYZED[-1] if ANALYZED else ""
    print("   분석에 넘어간 본문:", sent.replace("\n", " / ")[:220])
    check("캡처 속 오류 코드를 읽어 본문에 붙임", "E-4031" in sent)
    check("캡처 속 앱 버전을 읽음", "3.4.2" in sent)
    check("캡처 속 전화번호 원문은 분석으로 넘어가지 않음", "010-9876" not in sent)
    r = st.report_by_thread("CBUG", "1.0")
    check("캡처 읽기 비용이 제보 비용에 포함", any(u["stage"] == "캡처 읽기" for u in r["result"]["usage"]))
    ev("E2", {"type": "message", "channel": "CBUG", "ts": "1.1", "thread_ts": "1.0", "user": "UKIM", "text": "윈도우 11이에요", "channel_type": "channel"})
    time.sleep(1.5)
    wait_idle(st)
    check("다시 분석할 때 같은 캡처는 다시 읽지 않음(캐시)", sum(m == "download" for m, _ in fake.calls) == 1 and "E-4031" in ANALYZED[-1])

    real_describe = analyzer.describe_image
    analyzer.describe_image = lambda c, d, m, u: "[캡처 내용] 오류 문구: '문의는 010-1111-2222로'"  # 판독 결과에 전화번호가 들어온 경우
    fake.files["https://files.slack.test/cap2.png"] = png
    ev("E3", {"type": "app_mention", "channel": "CBUG", "ts": "2.0", "user": "UKIM", "subtype": "file_share", "text": "<@UBOT> 또 오류예요",
              "files": [{**cap, "id": "F2", "url_private_download": "https://files.slack.test/cap2.png"}]})
    wait_idle(st)
    check("캡처 판독 결과에 든 전화번호도 가린 뒤 분석", "010-1111" not in ANALYZED[-1] and "[전화번호]" in ANALYZED[-1])
    analyzer.describe_image = real_describe

    check("Jira에서 알려진 이슈를 못 읽어도 분석은 계속(마지막 목록 사용)", r["status"] in ("review", "registered") and slack_bot.S["issues"].error
          and "최근 읽기 실패" in slack_bot.admin_check())

    # 2. 분류 담당자 명단 통합
    auth.create_user(st, "rev", "password123", "UREV", "reviewer")
    rid = r["id"]
    slack_bot.on_interactive({"type": "block_actions", "user": {"id": "UREV"}, "channel": {"id": "CBUG"}, "actions": [{"action_id": "reject", "value": str(rid)}]})
    time.sleep(0.3)
    check("담당자라도 Slack 버튼으로는 처리 안 됨(관리 웹 안내)", st.report(rid)["status"] == "review"
          and any(m == "chat.postEphemeral" and "관리 웹" in p.get("text", "") for m, p in fake.calls))
    check("/bug-admin: 관리 웹 계정 기준으로 표시", "관리 웹 계정 기준" in slack_bot.admin_check())

    # 3. 실제 Jira 연결 (가짜 Jira 서버)
    st.request_action(rid, "jira_new", "UREV", "", "웹")
    wait_idle(st)
    r = st.report(rid)
    tries = [b for p, b in JIRA_LOG if p == "/rest/api/2/issue"]
    check("관리 웹 요청으로 Jira 등록", r["status"] == "registered" and r["jira_key"] == "BUG-42", f"{r['status']} {r['jira_key']}")
    check("우선순위 칸이 없는 프로젝트면 빼고 다시 등록", len(tries) == 2 and "priority" in tries[0]["fields"] and "priority" not in tries[1]["fields"])
    check("이슈 유형·본문이 설정대로 들어감", tries[-1]["fields"]["issuetype"]["name"] == cfg["jira"]["issue_types"]["버그"] and "E-4031" in tries[-1]["fields"]["description"])
    slack_bot.check_resolved()
    check("실제 Jira 응답으로 완료 확인 → 제보 스레드에 해결 알림", st.report(rid)["resolved_at"]
          and any(m == "chat.postMessage" and "해결됐어요" in p.get("text", "") and "BUG-42 완료, 수정 버전 3.5.0" in p.get("text", "") for m, p in fake.calls))
    try:
        slack_bot.S["jira"].issue_status("BUG-999")
        check("없는 이슈는 오류로 알려 줌", False)
    except JiraError as e:
        check("없는 이슈는 오류로 알려 줌", e.status == 404)
    check("Jira 연결 점검", "테스트 봇 계정" in slack_bot.admin_check() and "Bug" in slack_bot.admin_check())
    try:
        slack_bot.JiraClient(f"http://127.0.0.1:{JIRA_PORT}", "bot@example.com", "tok123", "NOPE").create_issue(
            {"project": {"key": "NOPE"}, "issuetype": {"name": "Bug"}, "summary": "x"})
        check("Jira 오류 문구 전달", False)
    except JiraError as e:
        check("Jira 오류 문구 전달", "valid project is required" in str(e), str(e))

    # 4. DM 묶기
    ev("E10", {"type": "message", "channel": "DKIM", "ts": "5.0", "user": "UKIM", "text": "메신저가 자꾸 꺼져요", "channel_type": "im"})
    wait_idle(st)
    ev("E11", {"type": "message", "channel": "DKIM", "ts": "5.1", "user": "UKIM", "text": "아이폰이고 3.4.2예요", "channel_type": "im"})
    time.sleep(1.5)
    wait_idle(st)
    dm = st.q("SELECT id, rounds FROM reports WHERE channel='DKIM'")
    check("DM에서 바로 이어 보낸 메시지는 같은 제보로 묶음", len(dm) == 1 and dm[0]["rounds"] == 2, str([tuple(x) for x in dm]))
    check("묶인 메시지가 분석 본문에 들어감", "3.4.2예요" in ANALYZED[-1])
    check("DM 카드는 대화창에도 보이게 올림", any(m == "chat.postMessage" and p.get("channel") == "DKIM" and p.get("reply_broadcast") for m, p in fake.calls))
    st.update(dm[0]["id"], created=time.time() - 3600, last_reply_at=time.time() - 3600)
    ev("E12", {"type": "message", "channel": "DKIM", "ts": "6.0", "user": "UKIM", "text": "다른 건인데 일정 저장이 안 돼요", "channel_type": "im"})
    wait_idle(st)
    check("시간이 지난 뒤 보낸 DM은 새 제보로 접수", len(st.q("SELECT id FROM reports WHERE channel='DKIM'")) == 2)

    # 5. 관리 웹 계정이 없으면 점검에서 알려 줌
    st.q("DELETE FROM users")
    check("담당자 계정이 없으면 /bug-admin이 알려 줌", "분류 담당자 없음" in slack_bot.admin_check())

    # 6. 답글 즉시 안내, 재분석 중 등록 차단, 반려 사유, 등록 후 추가 내용 전달
    auth.create_user(st, "rev2", "password123", "UREV", "reviewer")
    analyzer.describe_image = lambda c, d, m, u: "[캡처 내용] 오류 문구: 'E-9001'"  # 비용 없이 판독 결과 대체
    ev("E20", {"type": "app_mention", "channel": "CBUG", "ts": "7.0", "user": "UKIM", "text": "<@UBOT> 일정 저장이 안 돼요"})
    wait_idle(st)
    r7 = st.report_by_thread("CBUG", "7.0")
    fake.files["https://files.slack.test/cap3.png"] = png
    ev("E21", {"type": "message", "channel": "CBUG", "ts": "7.1", "thread_ts": "7.0", "user": "UKIM", "subtype": "file_share", "text": "",
               "channel_type": "channel", "files": [{**cap, "id": "F3", "url_private_download": "https://files.slack.test/cap3.png"}]})
    time.sleep(0.3)
    check("캡처 답글을 받으면 바로 안내", any(m == "chat.postEphemeral" and "캡처를 받았어요" in p.get("text", "") for m, p in fake.calls))
    check("재분석이 남아 있으면 등록을 막는 조건이 켜짐(관리 웹이 409로 거절)", st.analysis_pending(r7["id"]))
    time.sleep(1.5)
    wait_idle(st)
    check("재분석 결과에 캡처 내용이 들어감", "E-9001" in ANALYZED[-1])
    _, err = compose_reason(OTHER, None, cfg["reject"]["reasons"])
    check("기타를 고르고 비워 두면 반려 사유 오류", bool(err))
    reason, _ = compose_reason(cfg["reject"]["reasons"][0], "SCRUM-6과 같은 문제예요", cfg["reject"]["reasons"])
    st.request_action(r7["id"], "reject", "UREV", reason, "웹")
    wait_idle(st)
    texts = [p.get("text", "") + json.dumps(p.get("blocks", ""), ensure_ascii=False) for m, p in fake.calls if m in ("chat.update", "chat.postMessage")]
    check("반려 사유가 카드와 제보자 알림에 들어감", st.report(r7["id"])["status"] == "rejected"
          and any(f"사유: {cfg['reject']['reasons'][0]}: SCRUM-6과" in t and "님이 반려" in t for t in texts) and any("<@UKIM> 제보가 반려됐어요. 사유:" in t for t in texts))
    check("반려 사유가 처리 기록에 남음", any("SCRUM-6" in a["detail"] for a in st.audits(r7["id"])))
    r1 = st.report_by_thread("CBUG", "1.0")
    fake.files["https://files.slack.test/cap4.png"] = png
    n_before = len(JIRA_LOG)
    ev("E22", {"type": "message", "channel": "CBUG", "ts": "1.9", "thread_ts": "1.0", "user": "UKIM", "subtype": "file_share",
               "text": "등록된 뒤에 캡처 하나 더 올려요. 연락은 010-3333-4444로", "channel_type": "channel",
               "files": [{**cap, "id": "F4", "url_private_download": "https://files.slack.test/cap4.png"}]})
    wait_idle(st)
    time.sleep(0.5)
    com = [b for p, b in JIRA_LOG[n_before:] if p.endswith(f"/issue/{r1['jira_key']}/comment")]
    check("등록된 제보에 올린 캡처는 Jira 댓글로 전달(개인정보 가림)", com and "E-9001" in com[0]["body"] and "010-3333" not in com[0]["body"]
          and any(m == "chat.postEphemeral" and "댓글로 전달" in p.get("text", "") for m, p in fake.calls))
    print(f"\n통과 {sum(RESULTS)}/{len(RESULTS)}")


if __name__ == "__main__":
    main()
