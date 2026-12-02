import ast
import collections
import csv
import json
import os
import re
import sys

# 최근 평가 실행 결과를 평가 데이터와 합쳐 유형별 정확도·혼동 행렬·틀린 사례로 쪼개 봄
EVAL = os.path.dirname(os.path.abspath(__file__))
DATASETS = os.path.join(EVAL, "datasets")
RESULTS = os.path.join(EVAL, "results")
TASKS = {"cls": "분류", "ext": "추출", "score": "채점", "link": "이슈 연결"}
LABELS = ["버그", "문의", "개선 요청", "빈값"]


def load_jsonl(path):
    return [json.loads(l) for l in open(path, encoding="utf-8")]


def service_versions():
    # 서비스에 적용한 버전 (analysis/analyzer.py의 SERVICE_VERS를 실행하지 않고 읽음)
    src = open(os.path.join(os.path.dirname(EVAL), "analysis", "analyzer.py"), encoding="utf-8").read()
    return ast.literal_eval(re.search(r"SERVICE_VERS = (\{.*?\})", src).group(1))


def latest_run(task, dataset, version=None):
    rows = [r for r in csv.DictReader(open(os.path.join(RESULTS, f"{task}_results.csv"), encoding="utf-8-sig"))
            if r["dataset"] == dataset and (version is None or r["version"] == version)]
    return rows[-1] if rows else None


def pct(hits, n):
    return round(hits / n * 100, 1) if n else None


def group(rows, key, ok):
    g = collections.defaultdict(list)
    for r in rows:
        g[key(r)].append(ok(r))
    return [{"group": k, "n": len(v), "acc": pct(sum(v), len(v))} for k, v in sorted(g.items(), key=lambda kv: -len(kv[1]))]


def confusion(rows, gold, pred, labels):
    m = {g: {p: 0 for p in labels} for g in labels}
    for r in rows:
        if gold(r) in m and pred(r) in m[gold(r)]:
            m[gold(r)][pred(r)] += 1
    return {"labels": labels, "matrix": [[m[g][p] for p in labels] for g in labels]}


def analyze(task, dataset):
    run = latest_run(task, dataset, service_versions()[task])
    if not run:
        return None
    items = {x["id"]: x for x in load_jsonl(os.path.join(DATASETS, dataset))}
    recs = [r for r in load_jsonl(os.path.join(RESULTS, run["run_file"])) if not r["error"]]
    for r in recs:
        r["item"] = items.get(r["id"], {})
    out = {"task": task, "dataset": dataset, "version": run["version"], "run_at": run["run_at"], "n": len(recs),
           "summary": {k: run[k] for k in run if k not in ("run_at", "change", "version", "dataset", "model", "run_file")}}
    # 수작업 사례와 생성 사례의 정확도를 나눠 봐야 생성 데이터가 너무 쉬운지 알 수 있음
    main_ok = {"cls": lambda r: r["lenient"], "ext": lambda r: r["all_ok"], "score": lambda r: r["priority_lenient"] and all(s["lenient"] for s in r["slots"]),
               "link": lambda r: r["exact"]}[task]
    out["by_source"] = group(recs, lambda r: r["item"].get("source", "-"), main_ok)
    if task == "cls":
        out["by_label"] = group(recs, lambda r: r["label"], lambda r: r["lenient"])
        out["by_difficulty"] = group(recs, lambda r: r["difficulty"], lambda r: r["lenient"])
        out["by_type"] = group(recs, lambda r: r["item"].get("note") or "일반", lambda r: r["lenient"])
        out["confusion"] = confusion(recs, lambda r: r["label"], lambda r: r["pred"], LABELS)
        out["wrong"] = [{"id": r["id"], "report": r["report"], "gold": r["label"], "pred": r["pred"], "why": r["reasoning"]} for r in recs if not r["lenient"]]
    elif task == "ext":
        tag = lambda r: (r["item"].get("tags") or ["일반"])[0]  # noqa: E731
        out["by_field"] = [{"group": f, "n": len(recs), "acc": pct(sum(r[k] for r in recs), len(recs))} for f, k in [("환경", "env_ok"), ("앱 버전", "version_ok"), ("재현 절차", "steps_ok")]]
        out["by_type"] = group(recs, tag, lambda r: r["all_ok"])
        out["by_type_field"] = {f: group(recs, tag, lambda r, k=k: r[k]) for f, k in [("환경", "env_ok"), ("앱 버전", "version_ok"), ("재현 절차", "steps_ok")]}
        out["wrong"] = [{"id": r["id"], "report": r["report"], "type": tag(r),
                         "bad": [f for f, k in [("환경", "env_ok"), ("앱 버전", "version_ok"), ("재현 절차", "steps_ok")] if not r[k]],
                         "gold": r["gold"], "pred": {k: r["pred"][k] for k in ("environment", "app_version", "steps")}, "judge": r["judge_reason"]}
                        for r in recs if not r["all_ok"]]
    elif task == "score":
        slots = [(r, s) for r in recs for s in r["slots"]]
        out["by_metric"] = group(slots, lambda rs: f"{rs[0]['item'].get('label', '')} · {rs[1]['k']}", lambda rs: rs[1]["lenient"])
        out["by_kind"] = group(recs, lambda r: r["item"].get("kind", "-"), lambda r: r["priority_lenient"])
        out["severity_conf"] = confusion(recs, lambda r: r["item"]["severity"], lambda r: r["pred"]["severity"], [0, 1, 2])
        out["scope_conf"] = confusion(recs, lambda r: r["item"]["scope"], lambda r: r["pred"]["scope"], [0, 1, 2])
        out["priority_conf"] = confusion(recs, lambda r: r["gold_priority"], lambda r: r["pred"]["priority"], ["P1", "P2", "P3", "P4"])
        svc = [r for r in recs if r.get("service_ok") is not None]
        out["service_by_gold"] = group(svc, lambda r: r["item"]["service_related"], lambda r: r["service_ok"])
        out["wrong"] = []
        for r in recs:
            bad = [f"{s['k']} 정답 {s['gold']} → {s['pred']}" for s in r["slots"] if not s["lenient"]]
            bad += [] if r["priority_lenient"] else [f"우선순위 정답 {r['gold_priority']} → {r['pred']['priority']}"]
            bad += ["WorkHub 관련 판단"] if r.get("service_ok") is False else []
            bad += ["모름 판단"] if r.get("dont_know_ok") is False else []
            if bad:
                out["wrong"].append({"id": r["id"], "report": r["report"], "kind": r["item"].get("kind", "-"), "bad": bad, "why": r["reasoning"]})
    else:
        out["by_kind"] = group(recs, lambda r: r["item"].get("kind", "-"), lambda r: r["exact"])
        by = collections.defaultdict(lambda: [0, 0])
        for r in recs:
            by[r["item"].get("kind", "-")][0] += r["status_hits"]
            by[r["item"].get("kind", "-")][1] += r["n_matched"]
        out["status_by_kind"] = [{"group": k, "n": n, "acc": pct(h, n)} for k, (h, n) in by.items() if n]
        out["wrong"] = [{"id": r["id"], "report": r["report"], "kind": r["item"].get("kind", "-"), "gold": r["gold"], "pred": r["pred"],
                         "searches": [t["input"].get("keywords") for t in r["tools"] if isinstance(t["input"], dict)], "why": r["reasoning"]}
                        for r in recs if not (r["exact"] and r["status_hits"] == r["n_matched"])]
    return out


def table(rows, title):
    if not rows:
        return ""
    lines = [f"| {title} | 건수 | 정확도 |", "|---|---|---|"]
    lines += [f"| {r['group']} | {r['n']} | {'' if r['acc'] is None else str(r['acc']) + '%'} |" for r in rows]
    return "\n".join(lines) + "\n"


def conf_md(c, title):
    head = "| 정답 \\ 예측 | " + " | ".join(map(str, c["labels"])) + " |\n|---|" + "---|" * len(c["labels"]) + "\n"
    return f"**{title}**\n\n" + head + "\n".join(f"| {g} | " + " | ".join(map(str, row)) + " |" for g, row in zip(c["labels"], c["matrix"])) + "\n"


def to_md(reports):
    md = ["# 대규모 평가셋 상세 리포트\n"]
    for rep in reports:
        if not rep:
            continue
        s = rep["summary"]
        md.append(f"## {TASKS[rep['task']]} · {rep['dataset']} ({rep['version']}, {rep['n']}건, {rep['run_at']})\n")
        md.append(f"평균 {s['latency_mean_s']}초, p95 {s['latency_p95_s']}초, 비용 ${s['cost_usd']}\n")
        for key, title in [("by_source", "출처 (전체 항목 정답 기준)"), ("by_label", "정답 분류"), ("by_difficulty", "난이도"), ("by_type", "제보 유형"), ("by_field", "항목"),
                           ("by_metric", "분류 · 지표"), ("by_kind", "제보 유형"), ("service_by_gold", "WorkHub 관련 정답"), ("status_by_kind", "상태(확정/후보) 정확도")]:
            if key in rep:
                md.append(table(rep[key], title))
        for f, rows in rep.get("by_type_field", {}).items():
            md.append(table(rows, f"유형별 {f}"))
        for key, title in [("confusion", "혼동 행렬"), ("severity_conf", "심각도 혼동 행렬"), ("scope_conf", "영향 범위 혼동 행렬"), ("priority_conf", "우선순위 혼동 행렬")]:
            if key in rep:
                md.append(conf_md(rep[key], title))
        md.append(f"**틀린 사례 {len(rep['wrong'])}건**\n")
        for w in rep["wrong"][:40]:
            detail = {k: v for k, v in w.items() if k not in ("id", "report", "why", "judge")}
            md.append(f"- `{w['id']}` {w['report'].replace(chr(10), ' / ')[:90]}  \n  {json.dumps(detail, ensure_ascii=False)}")
        md.append("")
    return "\n".join(md)


if __name__ == "__main__":
    datasets = sys.argv[1:] or ["large.jsonl", "large_holdout.jsonl"]
    reports = [analyze(t, f"{t}_{d}") for t in TASKS for d in datasets]
    json.dump([r for r in reports if r], open(os.path.join(RESULTS, "report_large.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    open(os.path.join(RESULTS, "report_large.md"), "w", encoding="utf-8").write(to_md(reports))
    print("리포트:", os.path.join(RESULTS, "report_large.md"))
