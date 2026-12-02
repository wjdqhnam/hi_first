import base64
import json
import threading
import time
import urllib.error
import urllib.request


def http_json(url, body=None, headers=None, method="POST"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json; charset=utf-8", **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read()
    # Jira 상태 변경처럼 성공 시 본문 없이 204를 돌려주는 요청이 있음
    return json.loads(raw) if raw.strip() else {}


class JiraError(RuntimeError):
    def __init__(self, status, msg):
        super().__init__(f"Jira {status}: {msg}")
        self.status, self.msg = status, msg


class SlackAPI:
    def __init__(self, token, history_interval=60.0):
        self.token = token
        # 템플릿형 앱은 conversations.history·replies가 분당 1회로 제한될 수 있어 호출 간격을 강제
        self.history_interval = history_interval
        self.last_history = 0.0
        self.hlock = threading.Lock()

    def call(self, method, **params):
        for _ in range(3):
            try:
                out = http_json(f"https://slack.com/api/{method}", params, {"Authorization": f"Bearer {self.token}"})
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(int(e.headers.get("Retry-After", "1")))
                    continue
                raise
            if not out.get("ok"):
                raise RuntimeError(f"Slack {method}: {out.get('error')}")
            return out
        raise RuntimeError(f"Slack {method}: 429 반복")

    def download(self, url, limit=5 * 1024 * 1024):
        # Slack 비공개 파일은 봇 토큰을 실어 내려받아야 함 (files:read 권한 필요)
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read(limit + 1)
        if len(data) > limit:
            raise RuntimeError("파일이 5MB를 넘습니다")
        if data[:15].lower().startswith(b"<!doctype html") or data[:5].lower() == b"<html":
            raise RuntimeError("파일 대신 로그인 페이지가 왔습니다 (files:read 권한 확인)")
        return data

    def replies(self, channel, ts):
        with self.hlock:
            wait = self.last_history + self.history_interval - time.time()
            if wait > 0:
                time.sleep(wait)
            self.last_history = time.time()
            return self.call("conversations.replies", channel=channel, ts=ts, limit=15)["messages"]


class FakeSlack:
    # 가짜 이벤트 시험용: 호출을 기록하고 Slack처럼 ts를 돌려줌
    def __init__(self, history=None, files=None):
        self.calls, self.history, self.n, self.files = [], history or {}, 0, files or {}
        self.lock = threading.Lock()

    def call(self, method, **params):
        with self.lock:
            self.calls.append((method, params))
            self.n += 1
            if method == "auth.test":
                return {"ok": True, "user_id": "UBOT", "team": "fake"}
            return {"ok": True, "ts": params.get("ts") or f"9000.{self.n:04d}", "channel": params.get("channel")}

    def download(self, url, limit=5 * 1024 * 1024):
        self.calls.append(("download", {"url": url}))
        return self.files[url]

    def replies(self, channel, ts):
        self.calls.append(("conversations.replies", {"channel": channel, "ts": ts}))
        return self.history.get((channel, ts), [])


class MockJira:
    lock = threading.Lock()
    # 실제 Jira REST v2와 같은 필드 구조를 받아 SQLite에 기록
    def __init__(self, store, project):
        self.store, self.project = store, project
        store.q("CREATE TABLE IF NOT EXISTS jira_issues (key TEXT PRIMARY KEY, fields TEXT)")
        store.q("CREATE TABLE IF NOT EXISTS jira_comments (key TEXT, body TEXT)")
        store.q("CREATE TABLE IF NOT EXISTS jira_done (key TEXT PRIMARY KEY, status TEXT, fix TEXT)")

    def create_issue(self, fields):
        # 실제 Jira는 서버가 번호를 매기므로, 작업자 여러 개가 동시에 만들어도 번호가 겹치지 않게 잠금
        with MockJira.lock:
            n = self.store.q("SELECT COUNT(*) FROM jira_issues")[0][0] + 1
            key = f"{self.project}-{n}"
            self.store.q("INSERT INTO jira_issues VALUES (?, ?)", (key, json.dumps(fields, ensure_ascii=False)))
        return key

    def add_comment(self, key, body):
        self.store.q("INSERT INTO jira_comments VALUES (?, ?)", (key, body))

    def resolve(self, key, status="완료", fix=""):
        # 시험용: 개발자가 Jira에서 이슈를 완료한 상황
        self.store.q("INSERT OR REPLACE INTO jira_done VALUES (?, ?, ?)", (key, status, fix))

    def issue_status(self, key):
        r = self.store.q("SELECT status, fix FROM jira_done WHERE key=?", (key,))
        return {"done": True, "status": r[0]["status"], "fix": [f for f in [r[0]["fix"]] if f]} if r else {"done": False, "status": "할 일", "fix": []}

    def browse(self, key):
        return f"https://jira.example.local/browse/{key}"


class JiraClient:
    # Jira Cloud REST v2 (본문을 일반 텍스트로 받는 버전). 계정 이메일 + API 토큰으로 인증
    def __init__(self, base_url, email, token, project):
        self.base, self.project = base_url.rstrip("/"), project
        self.auth = {"Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()}

    def _call(self, path, body=None, method="POST"):
        try:
            return http_json(f"{self.base}{path}", body, self.auth, method)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                d = json.loads(raw)
                msg = "; ".join(d.get("errorMessages", []) + [f"{k}: {v}" for k, v in d.get("errors", {}).items()])
            except ValueError:
                msg = raw[:200]
            raise JiraError(e.code, msg or raw[:200]) from None

    def create_issue(self, fields):
        try:
            return self._call("/rest/api/2/issue", {"fields": fields})["key"]
        except JiraError as e:
            # 우선순위 칸이 입력 화면에 없는 프로젝트가 있어 빼고 한 번 더 시도
            if e.status == 400 and "priority" in e.msg and "priority" in fields:
                return self._call("/rest/api/2/issue", {"fields": {k: v for k, v in fields.items() if k != "priority"}})["key"]
            raise

    def add_comment(self, key, body):
        self._call(f"/rest/api/2/issue/{key}/comment", {"body": body})

    def issue_status(self, key):
        # 상태 이름은 프로젝트마다 달라서(완료, Done, 해결됨) 상태 분류(statusCategory)가 done인지로 판단
        f = self._call(f"/rest/api/2/issue/{key}?fields=status,fixVersions", method="GET")["fields"]
        return {"done": f["status"]["statusCategory"]["key"] == "done", "status": f["status"]["name"], "fix": [v["name"] for v in f.get("fixVersions") or []]}

    def check(self):
        me = self._call("/rest/api/2/myself", method="GET")
        p = self._call(f"/rest/api/2/project/{self.project}", method="GET")
        types = ", ".join(t["name"] for t in p.get("issueTypes", []))
        return f"{me.get('displayName', '?')} 계정, 프로젝트 {p.get('key')} (이슈 유형: {types})"

    def browse(self, key):
        return f"{self.base}/browse/{key}"
