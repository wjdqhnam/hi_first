import json
import os
import statistics
import time
import tomllib
import uuid
from datetime import datetime

import anthropic
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from analysis import analyzer, privacy
from analysis.analyzer import PRICE, SERVICE_VERS
from analysis.claude_cli import make_client
from connectors.api_clients import JiraClient
from connectors.known_issues import JiraIssueSource
from storage.database import ACTIONS, OTHER, Store, compose_reason
from web import auth

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 프로젝트 폴더(bug_service)
load_dotenv(os.path.join(BASE, ".env"))
CFG = tomllib.load(open(os.getenv("BUG_CONFIG", os.path.join(BASE, "config.toml")), "rb"))
BACKEND = CFG.get("llm", {}).get("backend", "api")
client = make_client(BACKEND, os.getenv("CLAUDE_API_KEY", "").strip())
LOG_PATH = os.path.join(BASE, "logs", "requests.jsonl")
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
COOKIE = "bug_session"
PII_EXTRA = [tuple(x) for x in CFG["analysis"]["pii_extra"]]

app = FastAPI(title="버그 제보 관리")
# 분석 시험 화면도 봇과 같은 알려진 이슈(실제 Jira)를 쓰도록 함
ISSUE_SRC = None
if CFG.get("issues", {}).get("source") == "jira" and CFG["jira"]["mode"] == "real":
    ISSUE_SRC = JiraIssueSource(JiraClient(CFG["jira"]["base_url"] or os.getenv("JIRA_BASE_URL", ""), os.getenv("JIRA_EMAIL", "").strip(), os.getenv("JIRA_TOKEN", "").strip(),
                                           CFG["jira"]["project"]), CFG["issues"]["label"], CFG["issues"]["ttl_sec"])


def fresh_issues():
    if ISSUE_SRC:
        ISSUE_SRC.refresh(analyzer.set_known)
STATIC = os.path.join(BASE, "web", "static")
app.mount("/static", StaticFiles(directory=STATIC), name="static")
ST = {}


def store():
    if "s" not in ST:
        ST["s"] = Store(os.path.join(BASE, CFG["storage"]["db"]))
    return ST["s"]


def user(request: Request):
    u = auth.session_user(store(), request.cookies.get(COOKIE))
    if not u:
        raise HTTPException(401, "로그인이 필요해요.")
    # 상태를 바꾸는 요청은 CSRF 토큰 확인
    if request.method != "GET" and not auth.hmac.compare_digest(request.headers.get("x-csrf-token", ""), u["csrf"]):
        raise HTTPException(403, "요청을 확인할 수 없어요. 새로 고침 후 다시 시도하세요.")
    return u


def page(name):
    # 화면 파일을 고치면 바로 반영되도록: HTML은 매번 새로 받고, CSS 주소에 수정 시각을 붙임
    html = open(os.path.join(STATIC, name), encoding="utf-8").read()
    ver = int(os.path.getmtime(os.path.join(STATIC, "app.css")))
    return HTMLResponse(html.replace("APPVER", str(ver)), headers={"Cache-Control": "no-cache"})


@app.get("/healthz")
def healthz():
    # 배포 환경의 상태 확인용 (DB를 열 수 있는지까지 확인)
    store().q("SELECT 1")
    return {"ok": True}


# ---------- 화면과 로그인 ----------

@app.get("/")
def index(request: Request):
    if not auth.session_user(store(), request.cookies.get(COOKIE)):
        return RedirectResponse("/login")
    return page("admin.html")


@app.get("/login")
def login_page():
    return page("login.html")


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(body: LoginBody, response: Response):
    token, err = auth.login(store(), body.username.strip(), body.password)
    if err:
        raise HTTPException(401, err)
    response.set_cookie(COOKIE, token, max_age=auth.SESSION_SEC, httponly=True, samesite="strict")
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response, u=Depends(user)):
    auth.logout(store(), request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(u=Depends(user)):
    return {"username": u["username"], "role": u["role"], "slack_id": u["slack_id"], "csrf": u["csrf"]}


# ---------- Slack 제보 ----------

def closed_info(st, rid):
    # 반려·등록 같은 마지막 처리 결과 (처리 기록에서 찾음)
    rows = st.q("SELECT at, actor, action, detail FROM audit WHERE report_id=? AND action IN ('rejected', 'Jira 완료') ORDER BY id DESC LIMIT 1", (rid,))
    if not rows:
        return None
    a = dict(rows[0])
    if a["action"] == "rejected":
        a["reason"] = a["detail"].split("에서 ", 1)[1] if "에서 " in a["detail"] else ""
    elif CFG["jira"]["mode"] == "real":
        a["url"] = f"{(CFG['jira']['base_url'] or os.getenv('JIRA_BASE_URL', '')).rstrip('/')}/browse/{a['detail']}"
    return a


def conf_low(res):
    return bool(res) and "낮음" in (res["cls"].get("confidence"), res["link"].get("confidence"))


def row_summary(r):
    res = json.loads(r["result"]) if r["result"] else None
    return {"id": r["id"], "created": r["created"], "updated": r["updated"], "channel": r["channel"], "user": r["user"],
            "status": r["status"], "rounds": r["rounds"], "jira_key": r["jira_key"], "closed": closed_info(store(), r["id"]),
            "label": res and res["label"], "priority": res and res["score"]["priority"],
            "action": res and res["action"], "title": (res["masked"] if res else "").strip().split("\n")[0][:120],
            "conf_low": conf_low(res), "overridden": bool(res and res.get("override")), "group_id": r["group_id"],
            "group_size": store().q("SELECT COUNT(*) FROM reports WHERE group_id=?", (r["group_id"],))[0][0] if r["group_id"] else 1,
            "overdue": overdue(r["status"], r["created"], res)}


def overdue(status, created, res):
    # 처리 기한: 접수부터 등록·반려까지, 우선순위별 시간 (config.toml [sla])
    return bool(status == "review" and res and time.time() > created + CFG["sla"]["hours"][res["score"]["priority"]] * 3600)


@app.get("/api/reports")
def reports(status: str = "", label: str = "", priority: str = "", q: str = "", sort: str = "", u=Depends(user)):
    rows = [row_summary(r) for r in store().q("SELECT * FROM reports ORDER BY created DESC LIMIT 500")]
    out = [r for r in rows if (not status or r["status"] == status) and (not label or r["label"] == label)
           and (not priority or r["priority"] == priority) and (not q or q.lower() in (r["title"] + " " + (r["jira_key"] or "")).lower())]
    # 급한 순(기본): 기한 초과 → 확인 필요 → 나머지(최신순). 화면이 구역 제목을 붙이도록 구역 이름을 함께 내려 줌
    for r in out:
        r["section"] = "overdue" if r["overdue"] else "check" if r["conf_low"] and r["status"] == "review" else "rest"
    if sort != "recent":
        out.sort(key=lambda r: ["overdue", "check", "rest"].index(r["section"]))
    return {"reports": out, "total": len(rows)}


@app.get("/api/reports/{rid}")
def report(rid: int, u=Depends(user)):
    st = store()
    r = st.report(rid)
    if not r:
        raise HTTPException(404, "제보를 찾을 수 없어요.")
    # 원문은 내려보내지 않고 개인정보를 가린 스레드만 보여 줌
    thread = [{"ts": m["ts"], "user": m["user"], "text": privacy.mask(m["text"], PII_EXTRA)[0]} for m in st.thread(r["channel"], r["root_ts"])]
    return {**row_summary(st.q("SELECT * FROM reports WHERE id=?", (rid,))[0]), "result": r["result"], "thread": thread,
            "audit": st.audits(rid), "actions": [a for a, (frm, _, _) in ACTIONS.items() if frm == r["status"]],
            "group_key": registered_key(st, rid),
            "same_pending": st.q("SELECT COUNT(*) FROM jobs WHERE report_id=? AND kind='same_check' AND done=0", (rid,))[0][0] > 0, "reject_reasons": [*CFG["reject"]["reasons"], OTHER], "group_reasons": CFG["reject"].get("group_reasons", []),
            "group": [{"id": m["id"], "status": m["status"], "user": m["user"], "jira_key": m["jira_key"],
                       "title": ((m["result"] or {}).get("masked") or "").strip().split("\n")[0][:80]} for m in st.group_members(rid)] if r["group_id"] else [],
            "candidates": with_jira_target(st, rid, st.group_candidates(rid)) if r["status"] not in ("rejected",) else [],
            "labels": analyzer.LABELS, "priorities": analyzer.PRIO[::-1]}


def registered_key(st, rid):
    return next((m["jira_key"] for m in st.group_members(rid) if m["status"] == "registered" and m["jira_key"]), None)


def with_jira_target(st, rid, cands):
    # 묶으면 Jira 이슈에 추가되는 후보는 화면에서 미리 알림 (이 제보 쪽이나 후보 쪽 묶음이 이미 등록된 경우)
    own = registered_key(st, rid)
    for c in cands:
        c["add_to"] = own or registered_key(st, c["id"])
    return cands


def regroup(st, ids):
    # 묶음이 바뀌면 묶음 안 제보들의 우선순위를 제보자 수로 다시 계산하고, 검토 대기 중이면 Slack 카드도 갱신
    done = set()
    for rid in ids:
        for m in st.group_members(rid):
            if m["id"] in done or not m["result"]:
                continue
            done.add(m["id"])
            st.update(m["id"], result=analyzer.reprioritize(m["result"], st.group_users(m["id"])))
            if m["status"] == "review":
                st.add_job("refresh", m["id"])


class GroupBody(BaseModel):
    target: int
    add_to_jira: bool = False


@app.post("/api/reports/{rid}/group")
def group(rid: int, body: GroupBody, u=Depends(user)):
    st = store()
    if not st.report(rid) or not st.report(body.target) or rid == body.target:
        raise HTTPException(400, "묶을 제보를 확인해 주세요.")
    actor = u["slack_id"] or u["username"]
    both = st.group_members(rid) + st.group_members(body.target)
    if any(m["status"] == "registering" for m in both):
        # 등록이 끝나면 묶음 전체가 Jira에 추가되므로, 처리 중에 묶으면 확인 없이 알림이 나가게 됨
        raise HTTPException(409, "Jira 등록을 처리 중인 묶음이에요. 끝난 뒤 다시 묶어 주세요.")
    keys = {m["jira_key"] for m in both if m["status"] == "registered" and m["jira_key"]}
    if len(keys) > 1:
        raise HTTPException(409, f"서로 다른 Jira 이슈({', '.join(sorted(keys))})로 등록된 묶음이라 합칠 수 없어요. Jira에서 중복으로 연결해 주세요.")
    resolved = next((m for m in both if m["status"] == "registered" and m.get("resolved_at")), None)
    if resolved:
        raise HTTPException(409, f"{resolved['jira_key']}는 이미 해결된 이슈예요. 업데이트로 해결되면 '최신 버전에서 해결' 사유로 반려하고, 다시 생긴 문제면 새로 등록해 주세요.")
    key = registered_key(st, rid) or registered_key(st, body.target)
    if key:
        # 등록된 묶음에 넣으면 Jira 댓글과 제보자 알림이 나가고 되돌릴 수 없으므로 화면에서 확인을 받은 경우만
        if not body.add_to_jira:
            raise HTTPException(409, f"이 묶음은 이미 {key}로 등록돼 있어요. 묶으면 검토 대기 제보가 {key}에 추가되고 제보자에게 알림이 가요.")
        if any(st.analysis_pending(m["id"]) for m in both if m["status"] == "review"):
            raise HTTPException(409, "추가 내용을 분석하는 중인 제보가 있어요. 분석이 끝난 뒤 묶어 주세요.")
    st.set_group(rid, body.target)
    st.audit(actor, "같은 문제로 묶음", rid, f"#{body.target}와 묶음")
    regroup(st, [rid])
    # 이미 Jira에 등록된 묶음에 들어오면 검토 대기 제보도 같은 이슈에 추가 (실제 처리는 봇)
    mem = st.group_members(rid)
    reg = next((m for m in mem if m["status"] == "registered" and m["jira_key"]), None)
    if reg:
        for m in mem:
            if m["status"] == "review":
                st.request_action(m["id"], "jira_add", actor, reg["jira_key"], "같은 문제 묶음")
    return {"ok": True}


@app.post("/api/reports/{rid}/ungroup")
def ungroup(rid: int, u=Depends(user)):
    st = store()
    r = st.report(rid)
    if r and r["status"] == "registering":
        raise HTTPException(409, "Jira 등록을 처리 중인 제보예요. 끝난 뒤 다시 빼 주세요.")
    rest = st.ungroup(rid)
    st.audit(u["slack_id"] or u["username"], "묶음에서 뺌", rid, "")
    regroup(st, [rid] + ([rest] if rest else []))
    return {"ok": True}


class OverrideBody(BaseModel):
    label: str
    priority: str
    reason: str


@app.post("/api/reports/{rid}/override")
def override(rid: int, body: OverrideBody, u=Depends(user)):
    st = store()
    r = st.report(rid)
    if not r or not r["result"]:
        raise HTTPException(404, "분석 결과가 있는 제보만 고칠 수 있어요.")
    if r["status"] in ("registering", "registered", "rejected"):
        raise HTTPException(409, "이미 처리된 제보는 고칠 수 없어요.")
    reason = body.reason.strip()
    if body.label not in analyzer.LABELS or body.priority not in analyzer.PRIO or not 2 <= len(reason) <= 300:
        raise HTTPException(400, "분류·우선순위를 고르고 사유를 2~300자로 적어 주세요.")
    res, actor = r["result"], u["slack_id"] or u["username"]
    before = f"{res.get('label_model') or res['label']}/{res['score'].get('priority_model', res['score']['priority'])}"
    res.setdefault("label_model", res["label"])
    res["label"] = body.label
    res["override"] = {"label": body.label, "priority": body.priority, "reason": reason, "actor": actor, "at": datetime.now().timestamp()}
    st.update(rid, result=analyzer.reprioritize(res, st.group_users(rid)))
    st.audit(actor, "담당자 수정", rid, f"{before} → {body.label}/{body.priority}: {reason}")
    # 담당자가 고친 판단은 다음 평가 데이터로 쓰려고 따로 모아 둠 (개인정보를 가린 본문만)
    with open(os.path.join(BASE, "data", "feedback.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"report_id": rid, "report": res.get("masked", ""), "model_label": res["label_model"],
                            "model_priority": res["score"]["priority_model"], "label": body.label, "priority": body.priority,
                            "reason": reason, "at": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")
    if r["status"] == "review":
        st.add_job("refresh", rid)
    return {"ok": True}


class ActionBody(BaseModel):
    action: str
    issue: str = ""
    template: str = ""
    reason: str = ""
    with_group: bool = False


@app.post("/api/reports/{rid}/action")
def action(rid: int, body: ActionBody, u=Depends(user)):
    if body.action not in ACTIONS:
        raise HTTPException(400, "알 수 없는 처리예요.")
    st = store()
    if body.action == "jira_add":
        r = st.report(rid)
        ids = {l["id"] for l in r["result"]["link"]["linked"]} if r and r["result"] else set()
        ids |= {registered_key(st, rid)} - {None}  # 같은 묶음이 등록된 이슈 (연쇄 추가가 Jira 오류로 실패했을 때 다시 추가)
        if body.issue not in ids:
            raise HTTPException(400, "연결된 이슈만 고를 수 있어요.")
    reason = ""
    if body.action == "reject":
        reason, err = compose_reason(body.template, body.reason, CFG["reject"]["reasons"])
        if err:
            raise HTTPException(400, err)
        if body.with_group and body.template not in CFG["reject"].get("group_reasons", []):
            raise HTTPException(400, "이 사유는 제보마다 사정이 달라서 묶인 제보에 함께 적용할 수 없어요.")
    if body.action in ("jira_new", "jira_add"):
        busy = next((m for m in st.group_members(rid) if m["id"] != rid and m["status"] in ("registering", "registered")), None)
        if busy and not (body.action == "jira_add" and body.issue == busy["jira_key"]):
            what = f"{busy['jira_key']}로 등록됐어요" if busy["jira_key"] else "Jira에 등록하는 중이에요"
            raise HTTPException(409, f"같은 묶음의 #{busy['id']}가 이미 {what}. 묶음 제보는 함께 처리돼요.")
    if body.action in ("jira_new", "jira_add") and st.analysis_pending(rid):
        raise HTTPException(409, "추가로 받은 내용을 분석하는 중이에요. 새 결과가 나온 뒤 다시 눌러 주세요.")
    # 실제 처리(Jira, Slack 카드 갱신)는 봇의 작업 대기열이 맡음
    actor = u["slack_id"] or u["username"]
    mem = st.group_members(rid)
    if not st.request_action(rid, body.action, actor, reason if body.action == "reject" else body.issue, "웹"):
        raise HTTPException(409, "이미 처리 중이거나 처리된 제보예요.")
    if body.action == "reject" and len(mem) > 1:
        if body.with_group:
            for m in mem:
                if m["id"] != rid and m["status"] == "review":
                    st.request_action(m["id"], "reject", actor, reason, "같은 문제 묶음")
        else:
            # 이 제보만 반려: 묶음에서 빼고, 남은 제보 중 가장 먼저 들어온 것이 대표가 되어 검토 대기로 남음
            rest = st.ungroup(rid)
            st.audit(actor, "묶음에서 뺌", rid, "이 제보만 반려하면서 묶음에서 뺌")
            regroup(st, [rid] + ([rest] if rest else []))
    return {"ok": True}


@app.get("/api/metrics")
def metrics(u=Depends(user)):
    rows = [dict(r) for r in store().q("SELECT * FROM reports")]
    res = [(r, json.loads(r["result"])) for r in rows if r["result"]]

    def count(key):
        return {k: sum(1 for _, x in res if key(x) == k) for k in sorted({key(x) for _, x in res})}

    done = [(r["updated"] - r["created"]) / 60 for r in rows if r["status"] in ("registered", "rejected")]
    asked = [r for r, x in res if r["rounds"] >= 2 or x["missing"]]
    costs = [x.get("cost_usd", 0) for _, x in res]
    return {"total": len(rows), "analyzed": len(res),
            "by_status": {s: sum(1 for r in rows if r["status"] == s) for s in sorted({r["status"] for r in rows})},
            "by_label": count(lambda x: x["label"]), "by_priority": count(lambda x: x["score"]["priority"]),
            "asked": len(asked), "answered": sum(1 for r in asked if r["rounds"] >= 2),
            "median_minutes_to_close": round(statistics.median(done), 1) if done else None, "closed": len(done),
            "cost_total": round(sum(costs), 4), "cost_avg": round(sum(costs) / len(costs), 5) if costs else None}


# ---------- 분석 시험 ----------

class ReportBody(BaseModel):
    report: str


@app.get("/api/issues")
def issues(u=Depends(user)):
    fresh_issues()
    return {"issues": analyzer.ISSUES, "releases": analyzer.RELEASES}


@app.post("/api/analyze")
def analyze(body: ReportBody, u=Depends(user)):
    report = body.report.strip()
    if not report:
        raise HTTPException(400, "제보 내용을 입력하세요.")
    if len(report) > 4000:
        raise HTTPException(400, "제보는 4000자 이내로 입력하세요.")
    request_id = uuid.uuid4().hex[:12]
    try:
        fresh_issues()
        result = analyzer.analyze(client, report, SERVICE_VERS)
    except (anthropic.APIError, RuntimeError) as e:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({"request_id": request_id, "report": report, "error": str(e)}, ensure_ascii=False) + "\n")
        raise HTTPException(502, f"분석 중 오류가 발생했습니다: {e}") from e
    cost = sum(x[k] * PRICE[k] for x in result["usage"] for k in PRICE) / 1_000_000
    result.update(request_id=request_id, cost_usd=round(cost, 5), versions=SERVICE_VERS, billing=BACKEND)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "user": u["username"], "report": report, **result}, ensure_ascii=False) + "\n")
    return result
