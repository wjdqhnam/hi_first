import json
import os
import sys
import tomllib

from dotenv import load_dotenv


# 시험용: data/의 더미 이슈·릴리스를 실제 Jira 프로젝트에 옮김 (이미 있는 버전·이슈는 건너뜀)
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 프로젝트 폴더(bug_service)
sys.path.insert(0, BASE)
from connectors.api_clients import JiraClient, JiraError  # noqa: E402
from connectors.known_issues import meta_block  # noqa: E402
load_dotenv(os.path.join(BASE, ".env"), override=True)
CFG = tomllib.load(open(os.path.join(BASE, "config.toml"), "rb"))
DONE = {"해결됨", "출시됨"}
DOING = {"수정 중", "조사 중", "개발 예정"}


def main():
    c = CFG["jira"]
    label = CFG["issues"]["label"]
    j = JiraClient(c["base_url"] or os.getenv("JIRA_BASE_URL", ""), os.getenv("JIRA_EMAIL", "").strip(), os.getenv("JIRA_TOKEN", "").strip(), c["project"])
    pid = int(j._call(f"/rest/api/2/project/{c['project']}", method="GET")["id"])
    have = {v["name"] for v in j._call(f"/rest/api/2/project/{c['project']}/versions", method="GET")}
    for r in json.load(open(os.path.join(BASE, "data", "releases.json"), encoding="utf-8"))["releases"]:
        if r["version"] not in have:
            j._call("/rest/api/2/version", {"name": r["version"], "projectId": pid, "released": r["status"] == "출시", "releaseDate": r["date"]})
            print("버전 생성", r["version"])
    found = j._call("/rest/api/3/search/jql", {"jql": f'project = {c["project"]} AND labels = "{label}"', "fields": ["summary"], "maxResults": 100})
    existing = {i["fields"]["summary"]: i["key"] for i in found.get("issues", [])}
    mapping = {}
    for it in json.load(open(os.path.join(BASE, "data", "known_issues.json"), encoding="utf-8"))["issues"]:
        if it["title"] in existing:
            mapping[it["id"]] = existing[it["title"]]
            continue
        key = j.create_issue({"project": {"key": c["project"]}, "issuetype": {"name": c["issue_types"]["기타"]}, "summary": it["title"],
                              "labels": [label], "description": f"시험용 알려진 이슈 (더미 데이터 {it['id']}에서 옮김)\n\n" + meta_block(it)})
        mapping[it["id"]] = key
        if it["fixed_in"]:
            # 만들기 화면에는 수정 버전 칸이 없어서 만든 뒤에 지정 (수정 API는 받아 줌)
            j._call(f"/rest/api/2/issue/{key}", {"fields": {"fixVersions": [{"name": it["fixed_in"]}]}}, method="PUT")
        target = "done" if it["status"] in DONE else "indeterminate" if it["status"] in DOING else None
        if target:
            ts = j._call(f"/rest/api/2/issue/{key}/transitions", method="GET")["transitions"]
            t = next((t for t in ts if t["to"]["statusCategory"]["key"] == target), None)
            if t:
                try:
                    j._call(f"/rest/api/2/issue/{key}/transitions", {"transition": {"id": t["id"]}})
                except JiraError as e:
                    print("상태 변경 실패", key, e)
        print("이슈 생성", it["id"], "→", key, it["title"])
    json.dump(mapping, open(os.path.join(BASE, "data", "jira_seed_map.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("완료:", len(mapping), "건")


if __name__ == "__main__":
    main()
