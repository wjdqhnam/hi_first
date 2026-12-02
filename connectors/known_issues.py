import re
import threading
import time

# 알려진 이슈를 실제 Jira에서 읽어 bug_llm이 쓰는 형식으로 바꿈
# 알려진 이슈 = 라벨(known-issue)이 붙은 이슈. 플랫폼·영향 버전 등은 설명의 [알려진 이슈 정보] 블록에서 읽음
META_HEAD = "[알려진 이슈 정보]"
META_KEYS = {"유형": "type", "기능": "component", "플랫폼": "platforms", "영향 버전": "affected", "수정 버전": "fixed_in",
             "키워드": "keywords", "우회 방법": "workaround"}
VER = re.compile(r"\d+\.\d+(?:\.\d+)?")


def meta_block(issue):
    # 시드 스크립트가 설명에 넣는 블록 (사람이 Jira에서 직접 고쳐도 되는 형식)
    aff = " ~ ".join(x for x in [issue.get("affected_from") or "", issue.get("affected_to") or ""] if x) or "-"
    return "\n".join([META_HEAD, f"유형: {issue['type']}", f"기능: {issue['component']}", f"플랫폼: {', '.join(issue['platforms'])}",
                      f"영향 버전: {aff}", f"수정 버전: {issue.get('fixed_in') or '-'}", f"키워드: {', '.join(issue['keywords'])}",
                      f"우회 방법: {issue.get('workaround') or '-'}"])


def adf_text(node):
    # 검색 API(v3)는 설명을 문서 구조(ADF)로 돌려주므로 문단·줄바꿈을 살려 텍스트로 풂
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return "\n"
    inner = "".join(adf_text(c) for c in node.get("content", []))
    return inner + "\n" if node.get("type") in ("paragraph", "heading", "listItem", "codeBlock") else inner


def parse_meta(desc):
    desc = adf_text(desc) if isinstance(desc, dict) else desc
    out, on = {}, False
    for line in (desc or "").splitlines():
        line = line.strip()
        if line == META_HEAD:
            on = True
            continue
        if on and ":" in line:
            k, _, v = line.partition(":")
            if k.strip() in META_KEYS:
                out[META_KEYS[k.strip()]] = v.strip()
    return out


def to_issue(j):
    f = j["fields"]
    m = parse_meta(f.get("description"))
    aff = VER.findall(m.get("affected", ""))
    fix = [v["name"] for v in f.get("fixVersions") or []]  # 릴리스 기능을 켜면 Jira의 수정 버전 칸이 우선
    fixed = fix[0] if fix else (VER.search(m.get("fixed_in", "")) or [None])[0]
    split = lambda s: [x.strip() for x in s.split(",") if x.strip() and x.strip() != "-"]  # noqa: E731
    return {"id": j["key"], "type": m.get("type", "버그"), "title": f["summary"], "component": m.get("component", ""),
            "platforms": split(m.get("platforms", "")), "keywords": split(m.get("keywords", "")),
            "affected_from": aff[0] if aff else None, "affected_to": aff[1] if len(aff) > 1 else None,
            "fixed_in": fixed, "status": f["status"]["name"], "workaround": None if m.get("workaround") in (None, "-") else m["workaround"]}


def to_releases(versions):
    rel = [{"version": v["name"], "date": v.get("releaseDate"), "status": "출시" if v.get("released") else "예정", "fixes": []}
           for v in versions if VER.fullmatch(v["name"])]
    rel.sort(key=lambda r: tuple(int(x) for x in r["version"].split(".")))
    out = [r for r in rel if r["status"] == "출시"]
    return {"app": "WorkHub", "latest": out[-1]["version"] if out else "", "releases": rel}


class JiraIssueSource:
    def __init__(self, jira, label="known-issue", ttl=300):
        self.jira, self.label, self.ttl = jira, label, ttl
        self.loaded_at, self.lock, self.error = 0.0, threading.Lock(), None

    def fetch(self):
        jql = f'project = {self.jira.project} AND labels = "{self.label}" ORDER BY key'
        issues, token = [], None
        while True:
            body = {"jql": jql, "fields": ["summary", "status", "description", "fixVersions"], "maxResults": 100}
            if token:
                body["nextPageToken"] = token
            r = self.jira._call("/rest/api/3/search/jql", body)
            issues += [to_issue(i) for i in r.get("issues", [])]
            token = r.get("nextPageToken")
            if not token or r.get("isLast", True):
                break
        versions = self.jira._call(f"/rest/api/2/project/{self.jira.project}/versions", method="GET")
        return issues, to_releases(versions)

    def refresh(self, apply, force=False):
        # 5분마다 다시 읽음. Jira가 잠시 안 되면 마지막으로 읽은 목록을 그대로 씀
        with self.lock:
            if not force and time.time() - self.loaded_at < self.ttl:
                return False
            try:
                apply(*self.fetch())
                self.error = None
            except Exception as e:
                self.error = str(e)[:200]
            self.loaded_at = time.time()
            return self.error is None


if __name__ == "__main__":
    src = {"type": "버그", "component": "로그인", "platforms": ["iOS"], "affected_from": "3.3.0", "affected_to": "3.3.2",
           "fixed_in": "3.3.3", "keywords": ["로그인", "강제 종료"], "workaround": "3.3.3 이상으로 업데이트"}
    fake = {"key": "SCRUM-9", "fields": {"summary": "iOS 로그인 직후 종료", "status": {"name": "완료"}, "description": "설명\n\n" + meta_block(src), "fixVersions": []}}
    got = to_issue(fake)
    assert got["platforms"] == ["iOS"] and got["affected_from"] == "3.3.0" and got["affected_to"] == "3.3.2" and got["fixed_in"] == "3.3.3", got
    assert to_issue({**fake, "fields": {**fake["fields"], "fixVersions": [{"name": "3.4.0"}]}})["fixed_in"] == "3.4.0"
    rel = to_releases([{"name": "3.3.3", "released": True}, {"name": "3.5.0", "released": False}, {"name": "기타"}])
    assert rel["latest"] == "3.3.3" and [r["status"] for r in rel["releases"]] == ["출시", "예정"]
    adf = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "[알려진 이슈 정보]"}, {"type": "hardBreak"},
                                                                       {"type": "text", "text": "플랫폼: iOS, Android"}]}]}
    assert parse_meta(adf)["platforms"] == "iOS, Android"
    print("known_issues ok")
