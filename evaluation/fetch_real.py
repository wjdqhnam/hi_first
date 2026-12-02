# 실제 공개 버그 수집: Firefox(Mozilla Bugzilla)와 VS Code(GitHub)에서 분류·중복 정답이 있는 제보를 받아 datasets/real/에 저장
import json
import os
import re
import time
import urllib.parse
import urllib.request

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "real")
UA = {"User-Agent": "bug-triage-eval/0.1", "Accept": "application/json"}
BZ = "https://bugzilla.mozilla.org/rest"
BOT = re.compile(r"bot|wptsync|intermittent|automation|treeherder|sheriff", re.I)
NOISE = re.compile(r"intermittent|perma|wpt|\[meta\]|crash in \[@|assertion failure|update .* to|tracking bug", re.I)


def get(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        return json.loads(r.read().decode())


def first_comment(bug_id):
    time.sleep(0.3)  # 공개 서버에 부담을 주지 않도록 천천히
    c = get(f"{BZ}/bug/{bug_id}/comment", {"include_fields": "text,count"})["bugs"][str(bug_id)]["comments"]
    return c[0]["text"] if c else ""


def clean(text, n=1200):
    # 링크·코드 블록·긴 공백을 줄여 제보 본문만 남김
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"https?://\S+", "[링크]", text)
    return re.sub(r"\s+", " ", text).strip()[:n]


def bz_bugs(params, want):
    base = {"product": "Firefox", "include_fields": "id,summary,type,creator,dupe_of,creation_time", "order": "bug_id DESC",
            "creation_time": "2023-01-01", "limit": want * 4}
    rows = get(f"{BZ}/bug", {**base, **params})["bugs"]
    return [b for b in rows if not BOT.search(b["creator"]) and not NOISE.search(b["summary"])]


def firefox_cls(n):
    out = []
    for typ, label in (("defect", "버그"), ("enhancement", "개선 요청")):
        got = 0
        for b in bz_bugs({"type": typ}, n):
            body = clean(first_comment(b["id"]))
            if len(body) < 60:
                continue
            out.append({"id": f"ff-{b['id']}", "report": f"{b['summary']}\n{body}", "label": label, "source": "Firefox Bugzilla", "url": f"https://bugzil.la/{b['id']}"})
            got += 1
            if got == n:
                break
    return out


def firefox_dupes(n_dupes):
    # 중복으로 닫힌 버그와 그 원본을 한 묶음(cluster)으로: 같은 묶음 = 같은 문제가 정답
    dupes = bz_bugs({"resolution": "DUPLICATE"}, n_dupes)
    by = {}
    for b in dupes:
        by.setdefault(b["dupe_of"], []).append(b)
    rows = []
    for target, ds in by.items():
        try:
            t = get(f"{BZ}/bug/{target}", {"include_fields": "id,summary,product"})["bugs"][0]
        except Exception:
            continue  # 비공개 원본은 건너뜀
        for b in [t, *ds]:
            body = clean(first_comment(b["id"]), 600)
            rows.append({"id": f"ffd-{b['id']}", "cluster": target, "report": f"{b['summary']}\n{body}", "source": "Firefox Bugzilla", "url": f"https://bugzil.la/{b['id']}"})
    return rows


def vscode_cls(n):
    out = []
    for lab, label in (("bug", "버그"), ("feature-request", "개선 요청")):
        time.sleep(7)  # 인증 없는 검색 API는 분당 10회 제한
        q = f"repo:microsoft/vscode is:issue is:closed label:{lab} created:>2024-01-01"
        items = get("https://api.github.com/search/issues", {"q": q, "per_page": 100})["items"]
        got = 0
        for it in items:
            body = clean(it.get("body") or "")
            if BOT.search(it["user"]["login"]) or len(body) < 60:
                continue
            out.append({"id": f"vsc-{it['number']}", "report": f"{it['title']}\n{body}", "label": label, "source": "VS Code GitHub", "url": it["html_url"]})
            got += 1
            if got == n:
                break
    return out


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    for name, fn in (("real_cls_firefox.jsonl", lambda: firefox_cls(40)), ("real_cls_vscode.jsonl", lambda: vscode_cls(30)),
                     ("real_dupes_firefox.jsonl", lambda: firefox_dupes(120))):
        rows = fn()
        with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        print(name, len(rows), "건")
