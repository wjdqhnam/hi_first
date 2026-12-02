import hashlib
import hmac
import html
import json
import os
import re
import threading
import time
import tomllib
import traceback
import urllib.parse

from fastapi import FastAPI, HTTPException, Request

from dotenv import load_dotenv

from analysis import analyzer, privacy
from analysis.analyzer import PRICE, SERVICE_VERS
from analysis.claude_cli import make_client
from connectors.api_clients import JiraClient, MockJira, SlackAPI
from connectors.known_issues import JiraIssueSource
from storage.database import Store

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 프로젝트 폴더(bug_service)
CFG = tomllib.load(open(os.getenv("BUG_CONFIG", os.path.join(BASE, "config.toml")), "rb"))
load_dotenv(os.path.join(BASE, ".env"))
SIGNING_SECRET = os.getenv("SLACK_SIGNING_SECRET", "")
ALLOWED_SUBTYPES = (None, "file_share", "thread_broadcast")
DONE = ("registering", "registered", "rejected")
WORKERS = 3  # 분석 1건이 10초 안팎이라 몰릴 때 대기를 줄이려고 병렬 처리

app = FastAPI(title="Slack 버그 제보 봇")
S = {}  # store, slack, jira, llm, bot_id: init()에서 채움 (시험 시 가짜로 교체)


def init(cfg=None, slack=None, llm=None, store=None):
    global CFG
    CFG = cfg or CFG
    S["store"] = store or Store(os.path.join(BASE, CFG["storage"]["db"]))
    S["slack"] = slack or SlackAPI(os.getenv("SLACK_BOT_TOKEN", ""), CFG["analysis"]["history_interval_sec"])
    S["llm"] = llm or make_client(CFG.get("llm", {}).get("backend", "api"), os.getenv("CLAUDE_API_KEY", "").strip())
    j = CFG["jira"]
    S["jira"] = MockJira(S["store"], j["project"]) if j["mode"] == "mock" else \
        JiraClient(j["base_url"] or os.getenv("JIRA_BASE_URL", ""), os.getenv("JIRA_EMAIL", ""), os.getenv("JIRA_TOKEN", ""), j["project"])
    S["bot_id"] = S["slack"].call("auth.test")["user_id"]
    # 알려진 이슈: 실제 Jira(라벨 known-issue) 또는 더미 파일
    S["issues"] = None
    if CFG.get("issues", {}).get("source") == "jira" and CFG["jira"]["mode"] == "real":
        S["issues"] = JiraIssueSource(S["jira"], CFG["issues"]["label"], CFG["issues"]["ttl_sec"])
        S["issues"].refresh(analyzer.set_known, force=True)
    recover()
    for _ in range(WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=periodic_loop, daemon=True).start()


def recover():
    # 처리 도중 재시작돼 작업만 사라진 제보를 되살림 (queued는 대기 작업이 남아 있음)
    st = S["store"]
    for row in st.q("SELECT id FROM reports WHERE status='analyzing'"):
        st.update(row["id"], status="queued")
        st.add_job("analyze", row["id"])
    # 웹에서 봇이 꺼진 동안 요청한 처리는 대기 작업이 남아 있으므로 건드리지 않음
    for row in st.q("SELECT id FROM reports WHERE status='registering' AND id NOT IN (SELECT report_id FROM jobs WHERE done=0)"):
        st.transition(row["id"], "registering", "review")


def verify(headers, raw):
    ts = headers.get("x-slack-request-timestamp", "0")
    if not SIGNING_SECRET or not ts.isdigit() or abs(time.time() - int(ts)) > 300:
        raise HTTPException(401, "invalid request")
    sig = "v0=" + hmac.new(SIGNING_SECRET.encode(), f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, headers.get("x-slack-signature", "")):
        raise HTTPException(401, "invalid signature")


def allowed(channel):
    chans = CFG["slack"]["channels"]
    if channel == CFG["slack"].get("triage_channel"):
        return False  # 담당자 알림 채널은 제보 접수 대상이 아님
    return channel.startswith("D") or not chans or channel in chans


# ---------- 수신: 3초 안에 응답해야 해서 DB 기록과 작업 등록만 하고 무거운 일은 worker로 ----------

@app.post("/slack/events")
async def events(request: Request):
    raw = await request.body()
    verify(request.headers, raw)
    return on_events_body(json.loads(raw))


def on_events_body(body):
    if body.get("type") == "url_verification":
        return {"challenge": body["challenge"]}
    if body.get("type") == "event_callback" and S["store"].first_seen(body["event_id"]):
        handle_event(body["event"])
    return {}


def handle_event(e):
    st, t = S["store"], e.get("type")
    if e.get("bot_id") or e.get("subtype") not in ALLOWED_SUBTYPES:
        return
    if t in ("message", "app_mention"):
        ch, ts, th, user = e["channel"], e["ts"], e.get("thread_ts"), e.get("user")
        if not allowed(ch):
            return
        st.save_message(ch, ts, th, user, message_text(e), file_meta(e))
        root = th or ts
        r = st.report_by_thread(ch, root)
        if e.get("channel_type") == "im" and not th and t == "message":
            g = dm_group_target(ch, user)
            if g:
                # DM에서 스레드 없이 이어 보낸 메시지는 직전 제보의 답글로 묶음
                st.save_message(ch, ts, g["root_ts"], user, message_text(e), file_meta(e))
                on_reply(g, e)
                return
        if t == "app_mention" or (e.get("channel_type") == "im" and not th):
            if r:
                on_reply(r, e)
            else:
                root_msg = st.message(ch, root)
                intake(ch, root, root_msg["user"] if root_msg else user, "멘션" if t == "app_mention" else "DM", user)
        elif r and f"<@{S['bot_id']}>" not in e.get("text", ""):
            on_reply(r, e)
    elif t == "reaction_added" and e.get("reaction") == CFG["slack"]["ticket_emoji"]:
        item = e["item"]
        if item.get("type") == "message" and allowed(item["channel"]):
            msg = st.message(item["channel"], item["ts"])
            intake(item["channel"], (msg or {}).get("thread_ts") or item["ts"], (msg or {}).get("user") or e.get("item_user"), "이모지", e["user"])


def file_meta(e):
    return [{"id": f.get("id"), "name": f.get("name", "파일"), "mimetype": f.get("mimetype", ""), "size": f.get("size", 0),
             "url": f.get("url_private_download") or f.get("url_private")} for f in e.get("files", [])]


def dm_group_target(channel, user):
    r = S["store"].latest_open_report(channel, user, DONE)
    if not r or r["rounds"] >= CFG["analysis"]["max_rounds"]:
        return None
    last = max(r["created"], r["last_reply_at"] or 0)
    return r if time.time() - last <= CFG["analysis"]["dm_group_minutes"] * 60 else None


def who(actor):
    return f"<@{actor}>" if re.fullmatch(r"[UW][A-Z0-9]+", actor) else actor


def slack_plain(text):
    # Slack 표기(<mailto:a|a>, <https://..|글자>, <#C1|채널>, &lt;)를 사람이 쓴 문장으로 되돌림
    text = re.sub(r"<@\w+>", "", text)
    text = re.sub(r"<mailto:([^|>]+)(?:\|[^>]*)?>", r"\1", text)
    text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", lambda m: m.group(1) if m.group(2) == m.group(1) else f"{m.group(2)} ({m.group(1)})", text)
    text = re.sub(r"<(https?://[^|>]+)>", r"\1", text)
    text = re.sub(r"<#\w+\|([^>]*)>", r"#\1", text)
    text = re.sub(r"<!(\w+)(?:\|[^>]*)?>", r"@\1", text)
    return html.unescape(text).strip()


def message_text(e):
    text = slack_plain(e.get("text", ""))
    files = [f.get("name", "파일") for f in e.get("files", [])]
    return text + (f"\n[첨부: {', '.join(files)}]" if files else "")


def intake(channel, root, reporter, via, actor):
    st = S["store"]
    if st.report_by_thread(channel, root):
        return
    r = st.create_report(channel, root, reporter, "")
    st.audit(actor, "접수", r["id"], via)
    st.add_job("analyze", r["id"])


def on_reply(r, e=None):
    st, user = S["store"], (e or {}).get("user")
    note = None
    if r["status"] == "registered" and r["jira_key"]:
        # 이미 등록된 제보에 덧붙인 내용(캡처 포함)은 Jira 이슈 댓글로 전달
        st.add_job("followup", r["id"], arg=e["ts"] if e else "")
        note = f"이미 {r['jira_key']}로 등록된 제보라, 보내 주신 내용은 그 이슈에 댓글로 전달할게요."
    elif r["status"] == "rejected":
        note = "반려된 제보라 반영하지 않아요. 다른 문제라면 새 메시지로 제보해 주세요."
    elif r["status"] == "registering":
        note = "Jira에 등록하는 중이에요. 등록이 끝난 뒤 다시 보내 주세요."
    elif r["rounds"] >= CFG["analysis"]["max_rounds"]:
        note = f"다시 분석은 최대 {CFG['analysis']['max_rounds']}번까지라 반영하지 못했어요. 담당자가 스레드를 직접 확인할 거예요."
    else:
        st.update(r["id"], last_reply_at=time.time())
        st.add_job("reanalyze", r["id"], CFG["analysis"]["debounce_sec"])
        has_file = bool((e or {}).get("files"))
        note = f"{'캡처를' if has_file else '내용을'} 받았어요. 약 {CFG['analysis']['debounce_sec']}초 뒤 반영해서 다시 분석할게요."
    if note and user and e:
        threading.Thread(target=ephemeral, args=(r["channel"], user, note)).start()


@app.post("/slack/interactive")
async def interactive(request: Request):
    raw = await request.body()
    verify(request.headers, raw)
    return on_interactive(json.loads(urllib.parse.parse_qs(raw.decode())["payload"][0]))


def on_interactive(p):
    st = S["store"]
    if p["type"] == "message_action":
        ch, m = p["channel"]["id"], p["message"]
        st.save_message(ch, m["ts"], m.get("thread_ts"), m.get("user"), message_text(m), file_meta(m))
        if allowed(ch):
            intake(ch, m.get("thread_ts") or m["ts"], m.get("user"), "바로가기", p["user"]["id"])
    elif p["type"] == "view_submission":
        text = p["view"]["state"]["values"]["report"]["text"]["value"]
        threading.Thread(target=post_and_intake, args=(p["view"]["private_metadata"], p["user"]["id"], text, "입력 창")).start()
    elif p["type"] == "block_actions":
        on_button(p)
    return {}


def on_button(p):
    # Slack은 제보 창구로만 두고 처리는 관리 웹에서 함. 예전 카드에 남은 버튼은 안내만 함
    threading.Thread(target=ephemeral, args=(p["channel"]["id"], p["user"]["id"], "제보 처리는 관리 웹에서 해요. 담당자가 확인할 거예요.")).start()


@app.post("/slack/commands")
async def commands(request: Request):
    raw = await request.body()
    verify(request.headers, raw)
    return on_command({k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()})


def on_command(f):
    text = f.get("text", "").strip()
    if f["command"] == "/bug-admin":
        return {"response_type": "ephemeral", "text": admin_check()}
    if text:
        threading.Thread(target=post_and_intake, args=(f["channel_id"], f["user_id"], text, "/bug")).start()
        return {"response_type": "ephemeral", "text": "제보를 접수했어요. 스레드에서 분석 결과를 알려 드릴게요."}
    S["slack"].call("views.open", trigger_id=f["trigger_id"], view={
        "type": "modal", "callback_id": "bug_report", "private_metadata": f["channel_id"],
        "title": {"type": "plain_text", "text": "버그 제보"}, "submit": {"type": "plain_text", "text": "제보"},
        "blocks": [{"type": "input", "block_id": "report", "label": {"type": "plain_text", "text": "무슨 문제가 있나요?"},
                    "element": {"type": "plain_text_input", "action_id": "text", "multiline": True, "max_length": 3000,
                                "placeholder": {"type": "plain_text", "text": "어떤 화면에서, 무엇을 했더니, 어떻게 됐는지 적어 주세요"}}}]})
    return {}


def post_and_intake(channel, user, text, via):
    msg = S["slack"].call("chat.postMessage", channel=channel, text=f"<@{user}> 님의 제보\n>{text}")
    S["store"].save_message(channel, msg["ts"], None, user, text)
    intake(channel, msg["ts"], user, via, user)


def ephemeral(channel, user, text):
    try:
        S["slack"].call("chat.postEphemeral", channel=channel, user=user, text=text)
    except Exception:
        traceback.print_exc()


def admin_check():
    lines = []
    try:
        lines.append(f"✅ Slack 연결: {S['slack'].call('auth.test').get('team')}")
    except Exception as e:
        lines.append(f"❌ Slack 연결: {e}")
    if S.get("socket"):
        lines.append("✅ Socket Mode로 연결됨")
    else:
        lines.append("✅ 서명 검증 키 설정됨" if SIGNING_SECRET else "❌ SLACK_SIGNING_SECRET 없음")
    if CFG.get("llm", {}).get("backend") == "claude_code":
        lines.append("✅ LLM: Claude Code 헤드리스 (구독 사용량, API 요금 없음)")
    else:
        lines.append("✅ LLM: Anthropic API" if os.getenv("CLAUDE_API_KEY") else "❌ CLAUDE_API_KEY 없음")
    ids = S["store"].reviewer_ids()
    if ids:
        lines.append(f"✅ 분류 담당자 {len(ids)}명 (관리 웹 계정 기준)")
    else:
        lines.append("❌ 분류 담당자 없음 (tools/create_user.py로 관리 웹 계정을 만드세요)")
    tc = CFG["slack"].get("triage_channel")
    lines.append(f"✅ 담당자 알림 채널: {tc}" if tc else "⚠️ 담당자 알림 채널 없음 (config.toml [slack] triage_channel에 채널 ID를 넣으면 새 제보·처리 기한 알림을 받아요)")
    if hasattr(S["jira"], "check"):
        try:
            lines.append(f"✅ Jira 연결: {S['jira'].check()}")
        except Exception as e:
            lines.append(f"❌ Jira 연결: {e}")
    src = S.get("issues")
    if src:
        lines.append(f"{'✅' if not src.error else '⚠️'} 알려진 이슈 {len(analyzer.ISSUES)}건 (Jira 라벨 {src.label}, 최신 버전 {analyzer.RELEASES['latest']})"
                     + (f" — 최근 읽기 실패: {src.error}" if src.error else ""))
    else:
        lines.append(f"ℹ️ 알려진 이슈 {len(analyzer.ISSUES)}건 (더미 데이터)")
    lines.append(f"ℹ️ 접수 채널: {CFG['slack']['channels'] or '봇이 초대된 모든 채널'}, Jira: {CFG['jira']['mode']}, 대기 작업 {S['store'].pending_jobs()}건")
    return "\n".join(lines)


# ---------- 처리: 작업 대기열 ----------

def worker():
    while True:
        job = S["store"].take_job()
        if not job:
            time.sleep(0.3)
            continue
        try:
            run_job(job)
        except Exception:
            traceback.print_exc()


def run_job(job):
    st, rid, kind = S["store"], job["report_id"], job["kind"]
    r = st.report(rid)
    if kind == "reanalyze" and time.time() - r["last_reply_at"] < CFG["analysis"]["debounce_sec"] - 0.5:
        return  # 그 뒤에 온 답글의 작업이 따로 있음
    if kind in ("analyze", "reanalyze"):
        # 같은 제보를 두 작업자가 동시에 분석하지 않도록 상태를 먼저 선점
        if r["status"] in DONE:
            return
        if not st.transition(rid, r["status"], "analyzing") or r["status"] == "analyzing":
            st.add_job(kind, rid, 2)
            return
        analyze(st.report(rid))
    elif kind == "rejected":
        actor, _, reason = job["arg"].partition("|")
        r = st.report(rid)
        by = "봇이 자동으로 닫았어요." if actor == "system" else f"{who(actor)} 님이 반려했어요."
        refresh_card(r, f"🚫 {by}" + (f"\n> 사유: {reason}" if reason else ""))
        if r["user"]:
            S["slack"].call("chat.postMessage", channel=r["channel"], thread_ts=r["root_ts"],
                            text=f"<@{r['user']}> 제보가 반려됐어요." + (f" 사유: {reason}" if reason else ""))
    elif kind == "same_check":
        same_check(rid)
    elif kind == "refresh":
        r = st.report(rid)
        if r["status"] == "review" and r["result"]:
            refresh_card(r)
    elif kind == "followup":
        followup(st.report(rid), job["arg"])
    else:
        register(r, kind, *job["arg"].split("|"))


def same_check(rid):
    # 같은 분류의 최근 제보 중 글자 유사도 상위 후보를 LLM으로 확인해 저장 (같은 쌍은 다시 묻지 않음). 관리 웹은 저장된 결과로 추천·참고·숨김을 정함
    st = S["store"]
    r = st.report(rid)
    if not r or not r["result"]:
        return
    usage = []
    for c in st.group_candidates(rid, raw=True):
        if c["grade"] != "참고" or st.same_result(rid, c["id"]):
            continue
        other = st.report(c["id"])
        try:
            st.save_same(rid, c["id"], analyzer.same_problem(S["llm"], r["result"]["masked"], other["result"]["masked"], usage))
        except Exception as e:
            print(f"같은 문제 확인 실패 #{rid}-#{c['id']}: {str(e)[:200]}")


def cascade(r, action, actor, arg):
    # 등록은 묶인 제보도 같은 Jira 이슈에 추가 (반려는 관리 웹에서 담당자가 고를 때만 함께 처리)
    st = S["store"]
    for m in st.group_members(r["id"]):
        if m["id"] != r["id"] and m["status"] == "review":
            st.request_action(m["id"], action, actor, arg, "같은 문제 묶음")


def periodic_loop():
    while True:
        time.sleep(CFG["analysis"].get("periodic_sec", 120))
        for f in (check_resolved, check_stale, check_sla):
            try:
                f()
            except Exception:
                traceback.print_exc()


def web_link(rid):
    return f"<{CFG.get('web', {}).get('url', 'http://127.0.0.1:8100')}/?view=report&id={rid}|관리 웹에서 보기>"


def notify_triage(text):
    # 담당자 채널 알림 실패가 분석·처리를 막으면 안 되므로 로그만 남김
    ch = CFG["slack"].get("triage_channel")
    if not ch:
        return
    try:
        S["slack"].call("chat.postMessage", channel=ch, text=text, unfurl_links=False)
    except Exception as e:
        print(f"담당자 채널 알림 실패: {str(e)[:200]}")


def summary_line(r):
    res = r["result"]
    title = (res.get("masked") or "").strip().split("\n")[0][:80]
    return f"#{r['id']} · {res['label']} · *{res['score']['priority']}* · {title}"


def check_stale():
    # 질문에 답이 없는 제보: remind_hours 뒤 한 번 다시 묻고, 그 뒤 close_days가 지나도 답이 없고 정보가 부족하면 닫음
    st, a, now = S["store"], CFG["analysis"], time.time()
    for r in st.reviewing():
        res = r["result"]
        if not r["analyzed_at"] or r["last_reply_at"] >= r["analyzed_at"] or not res["missing"] or r["rounds"] >= a["max_rounds"]:
            continue
        age = now - r["analyzed_at"]
        if not r["reminded"] and age >= a["remind_hours"] * 3600:
            st.update(r["id"], reminded=1)
            st.audit("system", "답변 독촉", r["id"])
            low = res["score"]["completeness"] < a["close_below_completeness"]
            qs = "\n".join(f"{i}. {q}" for i, q in enumerate(top_questions(res, a["max_questions"]), 1))
            S["slack"].call("chat.postMessage", channel=r["channel"], thread_ts=r["root_ts"],
                            text=(f"<@{r['user']}> " if r["user"] else "") + f"제보를 처리하려면 확인이 더 필요해요. 이 스레드에 답글로 알려 주세요.\n{qs}"
                            + (f"\n{a['close_days']}일 동안 답이 없으면 제보를 닫을게요." if low else ""))
        elif r["reminded"] and age >= (a["remind_hours"] * 3600 + a["close_days"] * 86400) \
                and res["score"]["completeness"] < a["close_below_completeness"] and len(st.group_members(r["id"])) == 1:
            st.request_action(r["id"], "reject", "system", "답이 없어 자동으로 닫았어요. 같은 문제가 계속되면 새로 제보해 주세요.", "자동")


def check_sla():
    # 접수부터 처리까지 기한(우선순위별)을 넘긴 제보를 담당자 채널에 한 번 알림
    if not CFG["slack"].get("triage_channel"):
        return  # 알릴 곳이 없으면 표시도 남기지 않음 (채널을 정한 뒤 경고가 나가게)
    st, hours, now = S["store"], CFG["sla"]["hours"], time.time()
    for r in st.reviewing():
        p = r["result"]["score"]["priority"]
        if r["sla_warned"] or now < r["created"] + hours[p] * 3600:
            continue
        st.update(r["id"], sla_warned=1)
        mem = st.group_members(r["id"])
        if any(m["sla_warned"] for m in mem if m["id"] != r["id"]):
            continue  # 같은 묶음은 이미 경고함
        st.audit("system", "처리 기한 초과", r["id"], f"{p} 기한 {hours[p]}시간")
        same = f" (같은 문제 {len(mem)}건)" if len(mem) > 1 else ""
        notify_triage(f"⏰ 처리 기한({hours[p]}시간)을 넘긴 제보가 있어요{same}\n{summary_line(r)}\n{web_link(r['id'])}")


def check_resolved():
    # shortcut: 등록된 이슈를 하나씩 조회함, 등록 건이 수백 개를 넘으면 JQL 한 번(key in ...)으로 묶어 조회
    st, status = S["store"], {}
    for r in st.unresolved_registered():
        key = r["jira_key"]
        if key not in status:
            try:
                status[key] = S["jira"].issue_status(key)
            except Exception as e:
                status[key] = None
                # 2분마다 반복되므로 처리 기록 대신 로그에만 남김 (지워진 이슈 등)
                print(f"Jira 상태 확인 실패 {key}: {str(e)[:200]}")
        s = status[key]
        if not s or not s["done"] or not st.mark_resolved(r["id"]):
            continue
        fix = f", 수정 버전 {', '.join(s['fix'])}" if s["fix"] else ""
        st.audit("system", "Jira 해결", r["id"], f"{key} {s['status']}{fix}")
        # 제보자 알림이 핵심이라 카드 수정보다 먼저 보냄
        if r["user"]:
            S["slack"].call("chat.postMessage", channel=r["channel"], thread_ts=r["root_ts"],
                            text=f"<@{r['user']}> 제보해 주신 문제가 해결됐어요. ({key} {s['status']}{fix}) 업데이트 후에도 같은 문제가 있으면 이 스레드에 알려 주세요.")
        refresh_card(st.report(r["id"]), f"✅ <{S['jira'].browse(key)}|{key}> 이슈가 해결됐어요 ({s['status']}{fix}).")


def followup(r, ts):
    # 등록된 이슈에 덧붙인 메시지와 캡처를 개인정보를 가린 뒤 Jira 댓글로 보냄
    m = S["store"].message(r["channel"], ts) if ts else None
    if not m:
        return
    usage = []
    caps = image_texts(json.loads(m.get("files") or "[]"), usage)
    body, _ = privacy.mask("\n".join([m["text"], *caps]).strip(), [tuple(x) for x in CFG["analysis"]["pii_extra"]])
    try:
        S["jira"].add_comment(r["jira_key"], f"Slack 스레드에 추가 내용이 올라왔어요.\n\n{body}")
        S["store"].audit("system", "Jira 댓글 추가", r["id"], r["jira_key"])
    except Exception as e:
        S["store"].audit("system", "Jira 댓글 실패", r["id"], str(e)[:200])


def thread_text(r):
    st = S["store"]
    msgs = st.thread(r["channel"], r["root_ts"])
    if not msgs or msgs[0]["ts"] != r["root_ts"]:
        # 봇 초대 전 메시지라 이벤트로 받지 못한 경우만 기록 API 사용
        for m in S["slack"].replies(r["channel"], r["root_ts"]):
            if not m.get("bot_id"):
                st.save_message(r["channel"], m["ts"], m.get("thread_ts"), m.get("user"), message_text(m), file_meta(m))
        msgs = st.thread(r["channel"], r["root_ts"])
    text = "\n".join(m["text"] for m in msgs if m["text"])
    files = [f for m in msgs for f in json.loads(m.get("files") or "[]")]
    # 앞에서만 자르면 제보자가 나중에 단 답글(질문에 대한 답)이 빠지므로 처음과 끝을 함께 남김
    return analyzer.clip(text, 4000), (msgs[0]["user"] if msgs else None), files


def image_texts(files, usage):
    # 스레드의 캡처 이미지를 읽어 본문에 붙일 문장으로 만듦 (같은 파일은 캐시를 써서 다시 읽지 않음)
    st, out = S["store"], []
    for f in [f for f in files if f["mimetype"] in analyzer.IMAGE_TYPES][:CFG["analysis"]["max_images"]]:
        if f["size"] > analyzer.IMAGE_MAX_BYTES or not f["url"]:
            out.append(f"[캡처 {f['name']}: 5MB를 넘거나 내려받을 수 없어 읽지 않음]")
            continue
        hit = st.q("SELECT text FROM image_cache WHERE file_id=?", (f["id"],))
        if hit:
            out.append(hit[0]["text"])
            continue
        try:
            u = []
            txt = analyzer.describe_image(S["llm"], S["slack"].download(f["url"]), f["mimetype"], u)
            usage += u
            st.q("INSERT OR REPLACE INTO image_cache VALUES (?, ?, ?)", (f["id"], txt, json.dumps(u)))
            out.append(txt)
        except Exception as e:
            st.audit("system", "캡처 읽기 실패", None, f"{f['name']}: {str(e)[:200]}")
            out.append(f"[캡처 {f['name']}: 읽지 못함]")
    return out


def analyze(r):
    st = S["store"]
    again = bool(r["card_ts"])
    if again:
        # 다시 분석은 새 답글로 올려 알림이 가게 하고, 이전 카드에는 지난 결과라고 표시함
        if r["result"]:
            refresh_card(r, "이전 분석 결과예요. 보내 주신 내용을 반영한 새 결과는 아래 답글에 있어요.")
        st.update(r["id"], card_ts=None)
        r = st.report(r["id"])
    card(r, "🔍 보내 주신 내용을 반영해 다시 분석하고 있어요…" if again else "🔍 제보를 분석하고 있어요…")
    text, root_user, files = thread_text(r)
    img_usage = []
    caps = image_texts(files, img_usage)
    if caps:
        # 캡처 판독 결과를 뒤에 붙인 뒤 자르면 캡처 내용이 통째로 빠지므로, 캡처 몫을 먼저 떼어 두고 본문을 줄임
        cap = "\n".join(caps)[:1500]
        text = analyzer.clip(text, 4000 - len(cap) - 1) + "\n" + cap
    if not text:
        st.update(r["id"], status="analysis_failed")
        card(st.report(r["id"]), "⚠️ 제보 본문을 가져오지 못했어요. 내용을 이 스레드에 적어 주세요.")
        return
    masked, found = privacy.mask(text, [tuple(x) for x in CFG["analysis"]["pii_extra"]])
    try:
        if S.get("issues"):
            S["issues"].refresh(analyzer.set_known)
        res = analyzer.analyze(S["llm"], masked, SERVICE_VERS)
        prev = r["result"] or {}
        if prev.get("override"):
            # 담당자가 고친 분류·우선순위는 다시 분석해도 유지
            res["label_model"], res["label"], res["override"] = res["label"], prev["override"]["label"], prev["override"]
        analyzer.reprioritize(res, st.group_users(r["id"]))
        res["usage"] = img_usage + res["usage"]
    except Exception as e:
        st.update(r["id"], status="analysis_failed", text=text)
        st.audit("system", "분석 실패", r["id"], str(e)[:300])
        card(st.report(r["id"]), "⚠️ 제보는 저장됐지만 분석에 실패했어요. 담당자가 다시 분석할 거예요.")
        return
    res.update(billing=CFG.get("llm", {}).get("backend", "api"), masked=masked, pii=found, cost_usd=round(sum(u[k] * PRICE[k] for u in res["usage"] for k in PRICE) / 1e6, 5))
    st.update(r["id"], status="review", result=res, text=text, rounds=r["rounds"] + 1, user=r["user"] or root_user,
              analyzed_at=time.time(), reminded=0)
    st.clear_same(r["id"])
    st.add_job("same_check", r["id"])
    st.audit("system", "분석", r["id"], f"{res['label']} {res['score']['priority']}")
    r = st.report(r["id"])
    refresh_card(r)
    if r["rounds"] == 1:
        notify_triage(f"{'🚨' if res['score']['priority'] == 'P1' else '🆕'} 새 제보가 들어왔어요\n{summary_line(r)}\n처리 방식: {res['action']}\n{web_link(r['id'])}")


def top_questions(res, n):
    # 질문은 bug_llm에서 중요한 순서로 정렬돼 있음
    return res["missing"][:n]


def card(r, text, blocks=None):
    kw = {"channel": r["channel"], "text": text, "blocks": blocks or [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}
    if r["card_ts"]:
        S["slack"].call("chat.update", ts=r["card_ts"], **kw)
    else:
        # DM은 스레드를 잘 안 보므로 대화창에도 함께 보이게 함
        extra = {"reply_broadcast": True} if r["channel"].startswith("D") else {}
        msg = S["slack"].call("chat.postMessage", thread_ts=r["root_ts"], **kw, **extra)
        S["store"].update(r["id"], card_ts=msg["ts"])


def refresh_card(r, closed_note=None):
    res = r["result"]
    sc, linked = res["score"], res["link"]["linked"]
    lines = [f"*{res['label']}* · 우선순위 *{sc['priority']}* · 정보 완성도 {sc['completeness']}%", f"처리 방식: {res['action']}"]
    lines += [f"_조정: {n}_" for n in sc.get("adjust", [])]
    for l in linked[:3]:
        lines.append(f"• {l['status']} `{l['id']}` {l['title']}\n   → {l['verdict']}" + (f" (임시 조치: {l['workaround']})" if l.get("workaround") else ""))
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}]
    qs = top_questions(res, CFG["analysis"]["max_questions"])
    if qs and not closed_note and r["rounds"] < CFG["analysis"]["max_rounds"]:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*이 스레드에 답글로 알려 주시면 더 정확해져요*\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1))}})
    if closed_note:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": closed_note}})
    elif r["status"] == "review" and res["action"] == analyzer.IT_ACTION:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "PC, 윈도우, 인터넷 연결 같은 문제는 IT 지원팀(헬프데스크)에 문의해 주세요. WorkHub를 쓰다가 생긴 문제라면 이 스레드에 알려 주세요."}})
    elif r["status"] == "review":
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "담당자가 확인한 뒤 처리 결과를 이 스레드로 알려 드릴게요."}})
    notes = [f"분석 {r['rounds']}회차"]
    if res.get("pii"):
        notes.append(f"개인정보 {len(res['pii'])}건을 가리고 분석함")
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": " · ".join(notes)}]})
    card(r, f"{res['label']} · {sc['priority']} · {res['action']}", blocks)


# ---------- Jira ----------

def jira_body(r):
    res, ext = r["result"], r["result"]["ext"]
    steps = "\n".join(f"# {s}" for s in ext.get("steps", [])) or "(없음)"
    linked = "\n".join(f"- {l['id']} ({l['status']}): {l['verdict']}" for l in res["link"]["linked"]) or "(없음)"
    return (f"*제보 원문 (개인정보 마스킹)*\n{res['masked']}\n\n*환경*: {ext.get('environment') or '미상'}\n*앱 버전*: {ext.get('app_version') or '미상'}\n"
            f"*재현 절차*\n{steps}\n\n*분석*: {res['label']} / {res['score']['priority']} / 완성도 {res['score']['completeness']}%\n"
            f"*연결 이슈*\n{linked}\n\nSlack 스레드: channel={r['channel']} ts={r['root_ts']}")


def register(r, kind, actor, issue=""):
    st, jira = S["store"], S["jira"]
    if r["status"] != "registering":
        return
    if kind == "jira_new":
        others = [m for m in st.group_members(r["id"]) if m["id"] != r["id"]]
        done = next((m for m in others if m["status"] == "registered" and m["jira_key"]), None)
        if done:
            kind, issue = "jira_add", done["jira_key"]
            st.audit("system", "같은 묶음 이슈로 변경", r["id"], f"#{done['id']}가 이미 {issue}로 등록돼 신규 대신 추가")
        elif any(m["status"] == "registering" and m["id"] < r["id"] for m in others):
            # 동시에 등록되면 id가 작은 제보가 먼저 만들고, 나머지는 그 이슈에 추가됨
            st.add_job(kind, r["id"], 2, arg=f"{actor}|{issue}")
            return
    try:
        if kind == "jira_new":
            res = r["result"]
            first = res["masked"].strip().splitlines()[0]
            key = jira.create_issue({
                "project": {"key": CFG["jira"]["project"]},
                "issuetype": {"name": CFG["jira"]["issue_types"].get(res["label"], CFG["jira"]["issue_types"]["기타"])},
                "summary": f"[Slack] {first[:80]}", "description": jira_body(r), "labels": ["slack-intake"],
                "priority": {"name": CFG["jira"]["priorities"][res["score"]["priority"]]}})
        else:
            key = issue
            jira.add_comment(key, "Slack에서 같은 문제 제보가 추가로 접수됐어요.\n\n" + jira_body(r))
    except Exception as e:
        st.transition(r["id"], "registering", "review")
        st.audit("system", "Jira 실패", r["id"], str(e)[:300])
        ephemeral(r["channel"], actor, f"Jira 처리에 실패했어요: {e}")
        return
    st.update(r["id"], status="registered", jira_key=key)
    st.audit(actor, "Jira 완료", r["id"], key)
    cascade(r, "jira_add", actor, key)
    verb = "로 등록" if kind == "jira_new" else "에 추가"
    refresh_card(st.report(r["id"]), f"✅ {who(actor)} 님이 <{jira.browse(key)}|{key}>{verb}했어요.")
    if r["user"]:
        S["slack"].call("chat.postMessage", channel=r["channel"], thread_ts=r["root_ts"],
                        text=f"<@{r['user']}> 제보해 주신 내용이 {key}{verb}됐어요. 진행 상황은 이 스레드로 알려 드릴게요.")


@app.on_event("startup")
def startup():
    if not S:
        init()


SOCKET_HANDLERS = {"events_api": on_events_body, "interactive": on_interactive, "slash_commands": on_command}


def socket_listener(client, req):
    # Socket Mode도 3초 안에 envelope_id로 응답해야 함, 핸들러는 HTTP 방식과 같은 함수 사용
    from slack_sdk.socket_mode.response import SocketModeResponse
    out = None
    try:
        out = SOCKET_HANDLERS[req.type](req.payload) if req.type in SOCKET_HANDLERS else None
    except Exception:
        traceback.print_exc()
    client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id, payload=out or None))


def run_socket():
    from slack_sdk.socket_mode import SocketModeClient
    init()
    S["socket"] = True
    sm = SocketModeClient(app_token=os.environ["SLACK_APP_TOKEN"])
    sm.socket_mode_request_listeners.append(socket_listener)
    sm.connect()
    print("Socket Mode 연결됨. Slack에서 봇을 불러 보세요. 종료: Ctrl+C")
    threading.Event().wait()


if __name__ == "__main__":
    run_socket()
