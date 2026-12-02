import argparse
import csv
import itertools
import json
import os
import statistics
import sys
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

EVAL = os.path.dirname(os.path.abspath(__file__))
DATASETS = os.path.join(EVAL, "datasets")
RESULTS = os.path.join(EVAL, "results")
sys.path.insert(0, os.path.dirname(EVAL))

from analysis import analyzer  # noqa: E402

CJK = re.compile(r"[一-鿿]")
PRICE = analyzer.PRICE
LABELS = ["버그", "문의", "개선 요청", "빈값"]
# 확신도(v4부터)별 정답률: 높음일수록 실제로 더 정확한지 확인하려는 지표
CONF_COLS = ["conf_high_acc", "conf_mid_acc", "conf_low_acc", "conf_low_rate"]
TASK_COLS = {
    "cls": ["strict_acc", "lenient_acc", "macro_f1"] + [f"acc_{l}" for l in LABELS] + CONF_COLS,
    "ext": ["all_correct", "env_acc", "version_acc", "steps_pass", "env_halluc", "version_halluc", "env_miss", "version_miss"],
    "score": ["metric_exact", "metric_lenient", "metric_within1", "severity_acc", "scope_acc", "priority_acc",
              "priority_lenient", "completeness_mae", "cjk_rate", "service_acc", "dont_know_acc", "frequency_acc", "work_impact_acc"],
    "link": ["exact_set", "recall", "false_link_rate", "status_acc", "no_link_acc", "tool_calls_mean"] + CONF_COLS,
}
COMMON = ["n", "errors", "latency_mean_s", "latency_p50_s", "latency_p95_s", "total_elapsed_s", "input_tokens",
          "cache_read_tokens", "cache_write_tokens", "output_tokens", "cost_usd", "cost_per_1k_usd", "judge_cost_usd"]

JUDGE = """너는 버그 제보의 재현 절차 추출 결과를 채점한다. 제보 원문, 기준 절차, 모델이 추출한 절차를 받는다.
아래를 모두 만족하면 pass=true다.
1. 기준 절차의 행동이 모델 절차에 모두 들어 있다. 표현이 다르거나 단계를 합치거나 나눠도 의미가 같으면 된다.
2. 원문에 없는 행동을 지어내지 않았다. 증상(꺼짐, 오류)을 단계로 적은 것은 감점하지 않는다.
3. 기준 절차가 비어 있으면, 모델 절차도 비어 있거나 원문에 명시된 행동만 있어야 한다.
reason은 한 문장."""
JUDGE_SCHEMA = analyzer.obj({"reason": analyzer.STR, "pass": {"type": "boolean"}})


def cost_of(usage):
    return sum(u.get(k, 0) * PRICE[k] for u in usage for k in PRICE) / 1_000_000


def mean(vals, digits=3):
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), digits) if vals else ""


def norm_env(s):
    s = (s or "").lower().replace(" ", "")
    for a, b in [("윈도우", "windows"), ("안드로이드", "android"), ("맥os", "macos"), ("엣지", "edge"), ("크롬", "chrome"), ("사파리", "safari")]:
        s = s.replace(a, b)
    return s


def env_ok(pred, golds, forbid):
    p = norm_env(pred)
    if not golds:
        return not p
    return bool(p) and any(norm_env(g) in p or p in norm_env(g) for g in golds) and not any(norm_env(f) in p for f in forbid)


def macro_f1(rows):
    f1s = []
    for l in LABELS:
        tp = sum(r["pred"] == l and r["label"] == l for r in rows)
        fp = sum(r["pred"] == l and r["label"] != l for r in rows)
        fn = sum(r["pred"] != l and r["label"] == l for r in rows)
        f1s.append(2 * tp / (2 * tp + fp + fn) if tp + fp + fn else 0.0)
    return round(sum(f1s) / len(f1s), 3)


def priorities(item):
    sevs = [item["severity"], *item["alt"].get("severity", [])]
    scopes = [item["scope"], *item["alt"].get("scope", [])]
    # 재현 빈도·업무 영향 정답이 있으면 우선순위 정답에도 반영 (없으면 기존 공식과 같음)
    extra = {k: item.get(k, "언급 없음") for k in ("frequency", "work_impact")}
    works = [extra["work_impact"], *item.get("alt", {}).get("work_impact", [])]
    gold = analyzer.priority_of(item["label"], {**item["metrics"], "severity": item["severity"], "scope": item["scope"], **extra})
    ok = {analyzer.priority_of(item["label"], {**item["metrics"], "severity": a, "scope": b, **extra, "work_impact": w})["priority"]
          for a, b, w in itertools.product(sevs, scopes, works)}
    return gold, ok


def judge_steps(client, item, steps, judge_usage):
    out = analyzer.call_json(client, "채점", JUDGE, f"제보: {item['report']}\n기준 절차: {item['steps']}\n모델 절차: {steps}", JUDGE_SCHEMA, judge_usage)[0]
    return out["pass"], out["reason"]


def run_item(client, task, ver, item):
    usage, judge_usage = [], []
    rec = {"id": item["id"], "report": item["report"], "error": ""}
    try:
        if task == "cls":
            out = analyzer.classify(client, item["report"], usage, ver)
            rec.update(pred=out["label"], label=item["label"], reasoning=out["reasoning"],
                       strict=out["label"] == item["label"], lenient=out["label"] == item["label"] or out["label"] in item["acceptable"],
                       difficulty=item["difficulty"], confidence=out.get("confidence"))
        elif task == "ext":
            out = analyzer.extract(client, item["report"], usage, ver)
            passed, reason = judge_steps(client, item, out["steps"], judge_usage)
            e_ok = env_ok(out["environment"], item["env"], item["env_forbid"])
            v_ok = out["app_version_norm"] == item["app_version"]
            rec.update(pred=out, gold={k: item[k] for k in ["env", "app_version", "steps"]}, env_ok=e_ok, version_ok=v_ok,
                       steps_ok=passed, judge_reason=reason, all_ok=e_ok and v_ok and passed,
                       env_halluc=not item["env"] and bool(out["environment"].strip()),
                       version_halluc=not item["app_version"] and bool(out["app_version_norm"]),
                       env_miss=bool(item["env"]) and not out["environment"].strip(),
                       version_miss=bool(item["app_version"]) and not out["app_version_norm"], has_env=bool(item["env"]),
                       has_version=bool(item["app_version"]))
        elif task == "score":
            out = analyzer.score(client, item["report"], item["label"], item["ext"], usage, ver)
            slots = []
            for k in analyzer.METRICS[item["label"]]:
                g, p, alt = item["metrics"][k], out[k], item["alt"].get(k, [])
                slots.append({"k": k, "gold": g, "pred": p, "exact": p == g, "lenient": p == g or p in alt, "within1": abs(p - g) <= 1})
            gold_p, ok_p = priorities(item)
            rec.update(pred={k: out.get(k) for k in [*analyzer.METRICS[item["label"]], "severity", "scope", "frequency", "work_impact", "completeness", "priority"]},
                       missing=out["missing"], reasoning=out["reasoning"], slots=slots,
                       severity_ok=out["severity"] == item["severity"] or out["severity"] in item["alt"].get("severity", []),
                       scope_ok=out["scope"] == item["scope"] or out["scope"] in item["alt"].get("scope", []),
                       gold_priority=gold_p["priority"], priority_ok=out["priority"] == gold_p["priority"], priority_lenient=out["priority"] in ok_p,
                       completeness_err=abs(out["completeness"] - gold_p["completeness"]),
                       has_cjk=bool(CJK.search(" ".join(out["missing"]) + out["reasoning"])),
                       # v6부터 나오는 판단이라 예측에 값이 있을 때만 채점
                       service_ok=(out["service_related"] in [item["service_related"], *item.get("service_alt", [])]) if "service_related" in out and "service_related" in item else None,
                       dont_know_ok=(set(out["dont_know"]) == set(item["dont_know"])) if "dont_know" in out and "dont_know" in item else None,
                       frequency_ok=(out["frequency"] in [item["frequency"], *item["alt"].get("frequency", [])]) if "frequency" in out and "frequency" in item else None,
                       work_impact_ok=(out["work_impact"] in [item["work_impact"], *item["alt"].get("work_impact", [])]) if "work_impact" in out and "work_impact" in item else None)
        else:
            out = analyzer.link(client, item["report"], item["label"], item["ext"], usage, ver)
            pred = {l["id"]: l["status"] for l in out["linked"]}
            gold = {l["id"]: l["status"] for l in item["links"]}
            matched = [i for i in pred if i in gold]
            rec.update(pred=pred, gold=gold, reasoning=out["reasoning"], tools=[{"input": t["input"], "ids": [o["id"] for o in t["output"]] if isinstance(t["output"], list) else t["output"]} for t in out["tools"]],
                       exact=set(pred) == set(gold), found=sum(i in pred for i in gold), n_gold=len(gold),
                       false_link=any(i not in gold for i in pred),
                       status_hits=sum(gold[i] in ("any", pred[i]) for i in matched), n_matched=len(matched), n_tools=len(out["tools"]),
                       confidence=out.get("confidence"))
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"
    rec.update(usage=usage, judge_usage=judge_usage, latency_s=round(sum(u["ms"] for u in usage) / 1000, 2))
    return rec


def conf_stats(rows, ok_key):
    # 확신도별 정답률과 "낮음" 비율 (확신도가 없는 버전은 빈칸)
    rs = [r for r in rows if r.get("confidence")]
    if not rs:
        return {c: "" for c in CONF_COLS}
    acc = lambda lv: mean([float(r[ok_key]) for r in rs if r["confidence"] == lv])  # noqa: E731
    return {"conf_high_acc": acc("높음"), "conf_mid_acc": acc("중간"), "conf_low_acc": acc("낮음"),
            "conf_low_rate": round(sum(r["confidence"] == "낮음" for r in rs) / len(rs), 3)}


def summarize(task, rows):
    ok = [r for r in rows if not r["error"]]
    lat = sorted(r["latency_s"] for r in ok) or [0]
    usage = [u for r in rows for u in r["usage"]]
    cost = cost_of(usage)
    s = {"n": len(rows), "errors": len(rows) - len(ok), "latency_mean_s": round(statistics.mean(lat), 2),
         "latency_p50_s": round(statistics.median(lat), 2), "latency_p95_s": round(lat[min(len(lat) - 1, int(len(lat) * 0.95))], 2),
         **{f"{k}_tokens": sum(u[k] for u in usage) for k in ["input", "cache_read", "cache_write", "output"]},
         "cost_usd": round(cost, 5), "cost_per_1k_usd": round(cost / len(rows) * 1000, 3),
         "judge_cost_usd": round(cost_of([u for r in rows for u in r["judge_usage"]]), 5)}
    b = lambda key, rs=ok: mean([float(r[key]) for r in rs])  # noqa: E731
    if task == "cls":
        s.update(strict_acc=b("strict"), lenient_acc=b("lenient"), macro_f1=macro_f1(ok),
                 **{f"acc_{l}": b("strict", [r for r in ok if r["label"] == l]) for l in LABELS}, **conf_stats(ok, "lenient"))
    elif task == "ext":
        s.update(all_correct=b("all_ok"), env_acc=b("env_ok"), version_acc=b("version_ok"), steps_pass=b("steps_ok"),
                 env_halluc=b("env_halluc", [r for r in ok if not r["has_env"]]), version_halluc=b("version_halluc", [r for r in ok if not r["has_version"]]),
                 env_miss=b("env_miss", [r for r in ok if r["has_env"]]), version_miss=b("version_miss", [r for r in ok if r["has_version"]]))
    elif task == "score":
        slots = [x for r in ok for x in r["slots"]]
        s.update(metric_exact=mean([float(x["exact"]) for x in slots]), metric_lenient=mean([float(x["lenient"]) for x in slots]),
                 metric_within1=mean([float(x["within1"]) for x in slots]), severity_acc=b("severity_ok"), scope_acc=b("scope_ok"),
                 priority_acc=b("priority_ok"), priority_lenient=b("priority_lenient"), completeness_mae=mean([r["completeness_err"] for r in ok], 1), cjk_rate=b("has_cjk"),
                 service_acc=mean([float(r["service_ok"]) for r in ok if r.get("service_ok") is not None]),
                 dont_know_acc=mean([float(r["dont_know_ok"]) for r in ok if r.get("dont_know_ok") is not None]),
                 frequency_acc=mean([float(r["frequency_ok"]) for r in ok if r.get("frequency_ok") is not None]),
                 work_impact_acc=mean([float(r["work_impact_ok"]) for r in ok if r.get("work_impact_ok") is not None]))
    else:
        s.update(exact_set=b("exact"), recall=round(sum(r["found"] for r in ok) / max(1, sum(r["n_gold"] for r in ok)), 3),
                 false_link_rate=b("false_link"), status_acc=round(sum(r["status_hits"] for r in ok) / max(1, sum(r["n_matched"] for r in ok)), 3),
                 no_link_acc=b("exact", [r for r in ok if not r["gold"]]), tool_calls_mean=mean([r["n_tools"] for r in ok], 2), **conf_stats(ok, "exact"))
    return s


def append_csv(path, cols, row):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerow(row)


def wrong(task, r):
    if r["error"]:
        return f"[오류] {r['error']}"
    if task == "cls":
        return None if r["lenient"] else f"정답={r['label']} 예측={r['pred']}"
    if task == "ext":
        bad = [k for k, v in [("환경", r["env_ok"]), ("버전", r["version_ok"]), ("절차", r["steps_ok"])] if not v]
        return f"[{','.join(bad)}] env={r['pred']['environment']!r} ver={r['pred']['app_version']!r} steps={r['pred']['steps']}" if bad else None
    if task == "score":
        bad = [f"{x['k']} {x['gold']}→{x['pred']}" for x in r["slots"] if not x["lenient"]]
        bad += [] if r["priority_lenient"] else [f"우선순위 {r['gold_priority']}→{r['pred']['priority']}"]
        bad += ["WorkHub 관련 판단"] if r.get("service_ok") is False else []
        bad += ["모름 판단"] if r.get("dont_know_ok") is False else []
        bad += ["재현 빈도"] if r.get("frequency_ok") is False else []
        bad += ["업무 영향"] if r.get("work_impact_ok") is False else []
        return ", ".join(bad) or None
    return None if r["exact"] and r["status_hits"] == r["n_matched"] else f"정답={r['gold']} 예측={r['pred']}"


def selftest():
    assert env_ok("Windows 11 Pro", ["윈도우 11"], []) and not env_ok("윈도우 11, 크롬", ["윈도우 11"], ["크롬"])
    assert env_ok("", [], []) and not env_ok("iOS 17", [], []) and not env_ok("", ["iOS 17"], [])
    item = {"label": "버그", "metrics": {"env": 2, "version": 2, "steps": 1, "result": 2, "evidence": 0}, "severity": 0, "scope": 0, "alt": {"severity": [1]}}
    gold, ok = priorities(item)
    assert gold == {"completeness": 70, "priority": "P4"} and ok == {"P4", "P3"}
    rows = [{"label": "버그", "pred": "버그"}, {"label": "문의", "pred": "버그"}, {"label": "빈값", "pred": "빈값"}]
    assert macro_f1(rows) == round((2 / 3 + 0 + 0 + 1) / 4, 3)
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", choices=list(TASK_COLS), required=False)
    ap.add_argument("--ver", default="v2")
    ap.add_argument("--change")
    ap.add_argument("--data", help="evaluation/datasets/ 아래 데이터 파일 (기본: <task>_eval.jsonl)")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--csv")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--backend", choices=["claude_code", "api"], help="비우면 config.toml의 [llm] backend")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not (args.task and args.change):
        ap.error("--task 와 --change 는 필수입니다")

    import anthropic
    from dotenv import load_dotenv
    load_dotenv(os.path.join(EVAL, "..", ".env"))
    import tomllib
    from analysis.claude_cli import make_client
    cfg = tomllib.load(open(os.path.join(EVAL, "..", "config.toml"), "rb"))
    client = make_client(args.backend or cfg.get("llm", {}).get("backend", "api"), os.getenv("CLAUDE_API_KEY", "").strip())
    with open(os.path.join(DATASETS, args.data or f"{args.task}_eval.jsonl"), encoding="utf-8") as f:
        items = [json.loads(line) for line in f if line.strip()][:args.limit]

    now = datetime.now()
    run_file = os.path.join(RESULTS, "runs", f"{args.task}_{args.ver}_{now:%Y%m%d_%H%M%S}.jsonl")
    os.makedirs(os.path.dirname(run_file), exist_ok=True)
    start = time.time()
    with ThreadPoolExecutor(5) as ex:
        rows = list(ex.map(lambda it: run_item(client, args.task, args.ver, it), items))
    elapsed = round(time.time() - start, 1)
    with open(run_file, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    s = summarize(args.task, rows)
    cols = ["run_at", "change", "version", "dataset", "model", *TASK_COLS[args.task], *COMMON, "run_file"]
    append_csv(args.csv or os.path.join(RESULTS, f"{args.task}_results.csv"), cols,
               {**s, "run_at": f"{now:%Y-%m-%d %H:%M:%S}", "change": args.change, "version": args.ver, "dataset": args.data or f"{args.task}_eval.jsonl", "model": analyzer.MODEL,
                "total_elapsed_s": elapsed, "run_file": os.path.relpath(run_file, RESULTS)})
    print(" ".join(f"{k}={s[k]}" for k in TASK_COLS[args.task]))
    print(f"errors={s['errors']} 평균 {s['latency_mean_s']}s p95 {s['latency_p95_s']}s 전체 {elapsed}s | ${s['cost_usd']} (1천 건당 ${s['cost_per_1k_usd']}) 채점 ${s['judge_cost_usd']}")
    print("틀린 건:")
    for r in rows:
        w = wrong(args.task, r)
        if w:
            print(f"  {r['id']} {w} | {r['report'][:45]}")
    print(f"run: {os.path.relpath(run_file, RESULTS)}")


if __name__ == "__main__":
    main()
