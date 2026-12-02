import json
import re
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, at REAL);
CREATE TABLE IF NOT EXISTS messages (channel TEXT, ts TEXT, thread_ts TEXT, user TEXT, text TEXT, PRIMARY KEY (channel, ts));
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, root_ts TEXT, user TEXT, text TEXT,
  status TEXT, result TEXT, rounds INTEGER DEFAULT 0, card_ts TEXT, jira_key TEXT,
  last_reply_at REAL DEFAULT 0, created REAL, updated REAL, UNIQUE (channel, root_ts));
CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, report_id INTEGER, arg TEXT, run_at REAL, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, pw TEXT, slack_id TEXT, role TEXT, created REAL);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id INTEGER, csrf TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS image_cache (file_id TEXT PRIMARY KEY, text TEXT, usage TEXT);
CREATE TABLE IF NOT EXISTS same_check (a INTEGER, b INTEGER, same INTEGER, confidence TEXT, reasoning TEXT, PRIMARY KEY (a, b));
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, actor TEXT, action TEXT, report_id INTEGER, detail TEXT);
"""


# 처리 요청: (현재 상태, 바뀔 상태, 작업 종류). 관리 웹이 요청하고 봇이 작업을 처리함
ACTIONS = {"jira_new": ("review", "registering", "jira_new"), "jira_add": ("review", "registering", "jira_add"),
           "reject": ("review", "rejected", "rejected"), "retry": ("analysis_failed", "queued", "analyze"),
           "reanalyze": ("review", "queued", "analyze")}


OTHER = "기타 (직접 입력)"


def compose_reason(choice, extra, reasons):
    # 반려 사유 = 템플릿 + 추가 설명. 기타는 직접 쓴 내용이 필수 (Slack과 관리 웹이 같은 규칙을 씀)
    extra = (extra or "").strip()
    if choice == OTHER:
        return (extra[:500], None) if len(extra) >= 2 else (None, "기타를 고르면 사유를 2자 이상 직접 적어 주세요.")
    if choice not in reasons:
        return None, "목록에 없는 사유예요."
    return (f"{choice}: {extra}" if extra else choice)[:500], None


def bigrams(text):
    t = re.sub(r"\s+", "", text or "")
    return {t[i:i + 2] for i in range(len(t) - 1)}


def jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


class Store:
    # shortcut: 연결 하나를 락으로 공유, 하루 수백 건 규모 기준이며 그 이상이면 PostgreSQL로 교체
    def __init__(self, path):
        # 봇과 관리 웹 두 프로세스가 같은 파일을 쓰므로 잠금 대기 시간을 둠
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        # 이전 버전 DB에는 첨부파일 칸이 없으므로 추가
        if "files" not in [r["name"] for r in self.db.execute("PRAGMA table_info(messages)")]:
            self.db.execute("ALTER TABLE messages ADD COLUMN files TEXT")
        # group_id: 같은 문제 묶음의 대표 제보 id, resolved_at: Jira 해결 알림 시각,
        # analyzed_at: 마지막 분석 시각(답변 독촉 기준), reminded·sla_warned: 독촉·기한 경고를 한 번만 보내기 위한 표시
        have = [r["name"] for r in self.db.execute("PRAGMA table_info(reports)")]
        for col, typ in [("group_id", "INTEGER"), ("resolved_at", "REAL"), ("analyzed_at", "REAL"),
                         ("reminded", "INTEGER DEFAULT 0"), ("sla_warned", "INTEGER DEFAULT 0")]:
            if col not in have:
                self.db.execute(f"ALTER TABLE reports ADD COLUMN {col} {typ}")

    def q(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            return cur.fetchall() if cur.description else cur.rowcount

    def first_seen(self, event_id):
        return self.q("INSERT OR IGNORE INTO events VALUES (?, ?)", (event_id, time.time())) == 1

    def save_message(self, channel, ts, thread_ts, user, text, files=None):
        self.q("INSERT OR REPLACE INTO messages (channel, ts, thread_ts, user, text, files) VALUES (?, ?, ?, ?, ?, ?)",
               (channel, ts, thread_ts or ts, user, text, json.dumps(files or [], ensure_ascii=False)))

    def thread(self, channel, root_ts):
        return [dict(r) for r in self.q("SELECT * FROM messages WHERE channel=? AND thread_ts=? ORDER BY CAST(ts AS REAL)", (channel, root_ts))]

    def message(self, channel, ts):
        rows = self.q("SELECT * FROM messages WHERE channel=? AND ts=?", (channel, ts))
        return dict(rows[0]) if rows else None

    def create_report(self, channel, root_ts, user, text):
        now = time.time()
        self.q("INSERT OR IGNORE INTO reports (channel, root_ts, user, text, status, created, updated) VALUES (?, ?, ?, ?, 'queued', ?, ?)",
               (channel, root_ts, user, text, now, now))
        return self.report_by_thread(channel, root_ts)

    def report(self, rid):
        rows = self.q("SELECT * FROM reports WHERE id=?", (rid,))
        return self._row(rows[0]) if rows else None

    def report_by_thread(self, channel, root_ts):
        rows = self.q("SELECT * FROM reports WHERE channel=? AND root_ts=?", (channel, root_ts))
        return self._row(rows[0]) if rows else None

    def _row(self, r):
        d = dict(r)
        d["result"] = json.loads(d["result"]) if d["result"] else None
        return d

    def update(self, rid, **kv):
        if "result" in kv:
            kv["result"] = json.dumps(kv["result"], ensure_ascii=False)
        sets = ", ".join(f"{k}=?" for k in kv)
        self.q(f"UPDATE reports SET {sets}, updated=? WHERE id=?", (*kv.values(), time.time(), rid))

    def transition(self, rid, frm, to):
        # 조건부 상태 변경: 중복 클릭·동시 요청 중 하나만 성공
        return self.q("UPDATE reports SET status=?, updated=? WHERE id=? AND status=?", (to, time.time(), rid, frm)) == 1

    def add_job(self, kind, rid, delay=0.0, arg=""):
        self.q("INSERT INTO jobs (kind, report_id, arg, run_at) VALUES (?, ?, ?, ?)", (kind, rid, arg, time.time() + delay))

    def take_job(self):
        with self.lock:
            row = self.db.execute("SELECT * FROM jobs WHERE done=0 AND run_at<=? ORDER BY run_at LIMIT 1", (time.time(),)).fetchone()
            if row:
                self.db.execute("UPDATE jobs SET done=1 WHERE id=?", (row["id"],))
            return dict(row) if row else None

    def pending_jobs(self):
        return self.q("SELECT COUNT(*) FROM jobs WHERE done=0")[0][0]

    def request_action(self, rid, action, actor, arg="", via="Slack"):
        frm, to, kind = ACTIONS[action]
        if not self.transition(rid, frm, to):
            return False
        self.audit(actor, kind, rid, f"{via}에서 {arg}".strip())
        self.add_job(kind, rid, arg=f"{actor}|{arg}")
        return True

    def reviewer_ids(self):
        # 분류 담당자 명단은 관리 웹 계정 하나로 관리
        return {r["slack_id"] for r in self.q("SELECT slack_id FROM users WHERE role IN ('admin', 'reviewer') AND slack_id != ''")}

    def latest_open_report(self, channel, user, statuses_done):
        marks = ",".join("?" * len(statuses_done))
        rows = self.q(f"SELECT * FROM reports WHERE channel=? AND user=? AND status NOT IN ({marks}) ORDER BY created DESC LIMIT 1",
                      (channel, user, *statuses_done))
        return self._row(rows[0]) if rows else None

    def unresolved_registered(self):
        return [self._row(r) for r in self.q("SELECT * FROM reports WHERE status='registered' AND jira_key IS NOT NULL AND resolved_at IS NULL")]

    def reviewing(self):
        return [self._row(r) for r in self.q("SELECT * FROM reports WHERE status='review' AND result IS NOT NULL")]

    def mark_resolved(self, rid):
        # 조건부 기록: 두 번 확인돼도 알림은 한 번만
        with self.lock:
            return self.db.execute("UPDATE reports SET resolved_at=? WHERE id=? AND resolved_at IS NULL", (time.time(), rid)).rowcount == 1

    def analysis_pending(self, rid):
        return self.q("SELECT COUNT(*) FROM jobs WHERE report_id=? AND done=0 AND kind IN ('analyze', 'reanalyze')", (rid,))[0][0] > 0

    def group_members(self, rid):
        r = self.report(rid)
        if not r or not r["group_id"]:
            return [r] if r else []
        return [self._row(x) for x in self.q("SELECT * FROM reports WHERE group_id=? ORDER BY id", (r["group_id"],))]

    def group_users(self, rid):
        mem = self.group_members(rid)
        return len({m["user"] for m in mem if m["user"]}) if len(mem) > 1 else 0

    def set_group(self, rid, target):
        # rid가 속한 묶음 전체를 target의 묶음으로 합침 (대표는 target 묶음의 대표)
        r, t = self.report(rid), self.report(target)
        canon = t["group_id"] or t["id"]
        old = r["group_id"] or r["id"]
        self.q("UPDATE reports SET group_id=? WHERE id=? OR group_id=?", (canon, canon, canon))
        self.q("UPDATE reports SET group_id=? WHERE id=? OR group_id=?", (canon, rid, old))
        return canon

    def ungroup(self, rid):
        r = self.report(rid)
        canon = r["group_id"]
        if not canon:
            return None
        self.q("UPDATE reports SET group_id=NULL WHERE id=?", (rid,))
        rest = [x["id"] for x in self.q("SELECT id FROM reports WHERE group_id=? ORDER BY id", (canon,))]
        if rid == canon and rest:
            # 대표가 빠지면 남은 제보 중 가장 먼저 들어온 것이 대표
            self.q(f"UPDATE reports SET group_id=? WHERE id IN ({','.join('?' * len(rest))})", (rest[0], *rest))
            canon = rest[0]
        if len(rest) == 1:
            self.q("UPDATE reports SET group_id=NULL WHERE id=?", (rest[0],))
        return rest[0] if rest else None

    def same_result(self, a, b):
        r = self.q("SELECT same, confidence, reasoning FROM same_check WHERE a=? AND b=?", (min(a, b), max(a, b)))
        return dict(r[0]) if r else None

    def save_same(self, a, b, out):
        self.q("INSERT OR REPLACE INTO same_check VALUES (?, ?, ?, ?, ?)", (min(a, b), max(a, b), int(out["same"]), out["confidence"], out["reasoning"]))

    def clear_same(self, rid):
        # 다시 분석해 내용이 바뀌면 이전 판단은 버림
        self.q("DELETE FROM same_check WHERE a=? OR b=?", (rid, rid))

    def group_candidates(self, rid, days=14, limit=5, raw=False):
        # shortcut: 문장 비교는 글자 두 개 묶음의 겹침 비율, 제보가 수천 건이 되면 임베딩 검색으로 교체
        r = self.report(rid)
        if not r or not r["result"]:
            return []
        mine = r["group_id"] or r["id"]
        links = {l["id"] for l in r["result"]["link"]["linked"] if l["status"] == "확정"}
        bg = bigrams(r["result"].get("masked", ""))
        rows = self.q("SELECT * FROM reports WHERE id!=? AND created>? AND result IS NOT NULL AND status IN ('review', 'registered', 'analysis_failed')",
                      (rid, time.time() - days * 86400))
        shared_out, pool = [], []
        for x in map(self._row, rows):
            if (x["group_id"] or x["id"]) == mine:
                continue
            res = x["result"]
            shared = links & {l["id"] for l in res["link"]["linked"] if l["status"] == "확정"}
            sim = jaccard(bg, bigrams(res.get("masked", "")))
            if shared:
                shared_out.append({"id": x["id"], "grade": "추천", "reason": f"같은 알려진 이슈 {', '.join(sorted(shared))}", "score": 2 + sim, "sim": sim})
            elif res["label"] == r["result"]["label"]:
                pool.append({"id": x["id"], "grade": "참고", "reason": f"문장 유사도 {sim:.0%}", "score": sim, "sim": sim})
        # 표현이 다른 같은 문제는 글자 유사도가 낮아(실제 사례 0.07) 기준값으로 거르면 AI에게 물을 기회도 없음:
        # 같은 분류의 최근 제보 중 유사도 상위 limit개는 기준 없이 모두 AI 확인 대상 (유사도는 순서만 정함)
        pool = sorted(pool, key=lambda c: -c["sim"])[:limit]
        if raw:
            return shared_out + pool
        # AI 확인 결과로 등급: 같음(높음·중간)→추천. 유사도 0.45 이상은 다름(높음)만 숨기고 나머지 참고, 0.45 미만은 추천이 아니면 숨김
        # (공격 시험에서 AI가 표현만 다른 같은 문제를 '다름(중간)'으로 보는 일이 있어, 글자가 비슷한 후보는 확신이 높을 때만 숨김)
        graded = list(shared_out)
        for c in pool:
            s = self.same_result(rid, c["id"])
            if s and s["same"] and s["confidence"] in ("높음", "중간"):
                c.update(grade="추천", reason=f"AI 확인: 같은 문제 (확신도 {s['confidence']}, 문장 유사도 {c['sim']:.0%})", why=s["reasoning"][:300])
            elif c["sim"] < 0.45 or (s and not s["same"] and s["confidence"] == "높음"):
                continue
            elif s:
                c["why"] = s["reasoning"][:300]
            graded.append(c)
        out = sorted(graded, key=lambda c: (c["grade"] != "추천", -c["score"]))
        for c in out[:limit]:
            x = self.report(c["id"])
            c.update(title=(x["result"].get("masked") or "").strip().split("\n")[0][:80], status=x["status"], user=x["user"], jira_key=x["jira_key"])
        return out[:limit]

    def audit(self, actor, action, rid, detail=""):
        self.q("INSERT INTO audit (at, actor, action, report_id, detail) VALUES (?, ?, ?, ?, ?)", (time.time(), actor, action, rid, detail))

    def audits(self, rid):
        return [dict(r) for r in self.q("SELECT at, actor, action, detail FROM audit WHERE report_id=? ORDER BY id", (rid,))]
