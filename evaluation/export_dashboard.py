import csv
import json
import os

# report_large.json을 대시보드에 올릴 CSV 3개로 바꿈 (요약, 유형별 분해, 틀린 사례)
EVAL = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(EVAL, "results")
OUT = os.path.join(RESULTS, "dashboard")
NAMES = {"cls": "분류", "ext": "추출", "score": "채점", "link": "이슈 연결"}
MAIN = {"cls": ("lenient_acc", "정확도(허용 답안 포함)"), "ext": ("all_correct", "세 항목 모두 정답"),
        "score": ("priority_lenient", "우선순위(한 단계 허용)"), "link": ("exact_set", "연결 정확히 일치")}
# 같은 데이터로 돌린 버전끼리만 비교표에 넣음
COMPARE = "채점 v9 비교"
DIMS = {"by_source": "출처", "by_label": "정답 분류", "by_difficulty": "난이도", "by_type": "제보 유형", "by_field": "항목",
        "by_metric": "분류·지표", "by_kind": "제보 유형", "service_by_gold": "WorkHub 관련 정답", "status_by_kind": "확정/후보 정확도"}


def write(name, cols, rows):
    with open(os.path.join(OUT, name), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def problem(task, w):
    if task == "cls":
        return f"정답 {w['gold']} → 예측 {w['pred']}"
    if task == "ext":
        return f"{', '.join(w['bad'])} 틀림 (예측: {w['pred']})"
    if task == "score":
        return " / ".join(w["bad"])
    return f"정답 {w['gold']} → 예측 {w['pred'] or '연결 없음'}"


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    summary, breakdown, wrong = [], [], []
    for rep in json.load(open(os.path.join(RESULTS, "report_large.json"), encoding="utf-8")):
        t, st = rep["task"], ("홀드아웃" if "holdout" in rep["dataset"] else "본 세트")
        key, label = MAIN[t]
        src = {r["group"]: r["acc"] for r in rep["by_source"]}
        summary.append({"key": f"{t}|{st}", "task": t, "task_name": NAMES[t], "set": st, "n": rep["n"], "metric": label,
                        "value": round(float(rep["summary"][key]) * 100, 1), "gen_acc": src.get("생성", ""), "hand_acc": src.get("수작업", ""),
                        "wrong": len(rep["wrong"]), "latency_mean_s": rep["summary"]["latency_mean_s"], "cost_usd": rep["summary"]["cost_usd"],
                        "version": rep["version"], "run_at": rep["run_at"]})
        for dk, dname in DIMS.items():
            for g in rep.get(dk, []):
                breakdown.append({"key": f"{t}|{st}|{dname}|{g['group']}", "task": t, "set": st, "dimension": dname, "group": g["group"],
                                  "n": g["n"], "acc": g["acc"]})
        for f, rows in rep.get("by_type_field", {}).items():
            for g in rows:
                breakdown.append({"key": f"{t}|{st}|유형별 {f}|{g['group']}", "task": t, "set": st, "dimension": f"유형별 {f}", "group": g["group"],
                                  "n": g["n"], "acc": g["acc"]})
        for w in rep["wrong"]:
            wrong.append({"key": f"{t}|{st}|{w['id']}", "task": t, "set": st, "kind": w.get("kind") or w.get("type") or "-",
                          "report": w["report"].replace("\n", " / ")[:160], "problem": problem(t, w)[:200]})
    write("large_summary.csv", list(summary[0]), summary)
    write("large_breakdown.csv", list(breakdown[0]), breakdown)
    write("large_wrong.csv", list(wrong[0]), wrong)
    # 채점 버전 비교: 대규모 세트에서 버전별 마지막 측정
    cols = ["priority_lenient", "priority_acc", "metric_exact", "severity_acc", "frequency_acc", "work_impact_acc", "service_acc", "latency_mean_s", "cost_per_1k_usd"]
    last = {}
    for r in csv.DictReader(open(os.path.join(RESULTS, "score_results.csv"), encoding="utf-8-sig")):
        if r["dataset"].startswith("score_large") and r["change"].startswith(COMPARE):
            last[(r["version"], r["dataset"])] = r
    vers = [{"key": f"{v}|{'홀드아웃' if 'holdout' in d else '본 세트'}", "version": v, "set": "홀드아웃" if "holdout" in d else "본 세트", "run_at": r["run_at"],
             **{c: r[c] for c in cols}} for (v, d), r in sorted(last.items())]
    write("score_versions.csv", list(vers[0]), vers)
    print(len(summary), len(breakdown), len(wrong), len(vers))
