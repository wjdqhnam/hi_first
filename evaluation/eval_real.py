# 실제 공개 버그(Firefox Bugzilla, VS Code GitHub)로 평가: ① 서비스 분류 프롬프트 정확도 ② 같은 문제 묶기 후보(문장 유사도) 정확도
import itertools
import json
import os
import re
import sys
import time
import tomllib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

EVAL = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(EVAL)
sys.path.insert(0, BASE)
from analysis import analyzer  # noqa: E402
from storage.database import bigrams, jaccard  # noqa: E402

REAL = os.path.join(EVAL, "datasets", "real")
TEMPLATE = re.compile(r"User Agent:.*?(?=###|$)|Mozilla/5\.0 \([^)]*\)[^#]*|#+ ?(Steps to reproduce|Actual results|Expected results)|"
                      r"(Steps to reproduce|Actual results|Expected results):?", re.I)


def load(name):
    return [json.loads(x) for x in open(os.path.join(REAL, name), encoding="utf-8") if x.strip()]


def load_dupes():
    # 원본 버그가 다시 다른 버그의 중복으로 닫히면 같은 버그가 두 묶음에 들어감: 그런 묶음은 같은 문제이므로 합치고 같은 버그는 한 번만 남김
    rows = load("real_dupes_firefox.jsonl")
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x
    first = {}
    for r in rows:
        if r["id"] in first:
            parent[find(r["cluster"])] = find(first[r["id"]])
        else:
            first[r["id"]] = r["cluster"]
    out, seen = [], set()
    for r in rows:
        if r["id"] not in seen:
            seen.add(r["id"])
            out.append({**r, "cluster": find(r["cluster"])})
    return out


def eval_grouping():
    rows = load_dupes()
    for r in rows:
        r["bg"] = bigrams(r["report"])
        # Bugzilla 제보 양식의 공통 문구(브라우저 정보, 단계 제목)를 빼고 증상 문장만 남긴 버전
        r["core"] = TEMPLATE.sub(" ", r["report"])
    pairs = list(itertools.combinations(rows, 2))
    sims = [(jaccard(a["bg"], b["bg"]), a["cluster"] == b["cluster"]) for a, b in pairs]
    same = sum(s for _, s in sims)
    print(f"[묶기] Firefox 중복 버그 {len(rows)}건 ({len({r['cluster'] for r in rows})}개 문제), 쌍 {len(pairs)}개, 정답상 같은 문제 쌍 {same}개")
    print("   문장 유사도 기준별 (서비스 기본값 0.45)")
    for th in (0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6):
        tp = sum(1 for v, s in sims if v >= th and s)
        fp = sum(1 for v, s in sims if v >= th and not s)
        print(f"   {th:<4} 후보 {tp + fp:>5} · 정밀도 {tp / (tp + fp) if tp + fp else 0:6.1%} · 재현율 {tp / same:6.1%} (맞음 {tp}, 다른 문제 {fp})")
    # 실제 화면처럼 제보마다 유사도 상위 5개를 후보로 보여 줄 때, 진짜 같은 문제가 그 안에 있는가 (서식 문구 제거 전·후)
    for name, key in (("원문 그대로", "report"), ("서식 문구 제거", "core")):
        for r in rows:
            r["b2"] = bigrams(r[key])
        hit = top1 = 0
        for r in rows:
            ranked = sorted((x for x in rows if x is not r), key=lambda x: -jaccard(r["b2"], x["b2"]))[:5]
            hit += any(x["cluster"] == r["cluster"] for x in ranked)
            top1 += ranked[0]["cluster"] == r["cluster"]
        print(f"   제보당 상위 5개 후보 [{name}]: 같은 문제가 5개 안에 있음 {hit / len(rows):.1%}, 1순위가 같은 문제 {top1 / len(rows):.1%}")
    worst = sorted(((v, a, b) for (a, b), (v, s) in zip(pairs, sims) if not s), key=lambda x: -x[0])[:3]
    for v, a, b in worst:
        print(f"   ✗ 유사도 {v:.2f}: \"{a['report'][:60]}\" / \"{b['report'][:60]}\"".replace("\n", " "))


def eval_cls():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE, ".env"))
    from analysis.claude_cli import make_client
    cfg = tomllib.load(open(os.path.join(BASE, "config.toml"), "rb"))
    client = make_client(cfg.get("llm", {}).get("backend", "api"), os.getenv("CLAUDE_API_KEY", "").strip())
    ver = analyzer.SERVICE_VERS["cls"]
    out_path = os.path.join(EVAL, "results", f"real_cls_{ver}_{time.strftime('%Y%m%d_%H%M%S')}.jsonl")

    def one(x):
        try:
            got = analyzer.classify(client, x["report"], [], ver)
            return {**x, "pred": got["label"], "confidence": got.get("confidence"), "reasoning": got["reasoning"]}
        except Exception as e:
            return {**x, "pred": "오류", "confidence": None, "reasoning": str(e)[:200]}

    for name in ("real_cls_firefox.jsonl", "real_cls_vscode.jsonl"):
        rows = load(name)
        t = time.time()
        with ThreadPoolExecutor(5) as ex:
            res = list(ex.map(one, rows))
        with open(out_path, "a", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in res)
        ok = [r for r in res if r["pred"] == r["label"]]
        print(f"\n[분류] {res[0]['source']} {len(res)}건 · 정답률 {len(ok) / len(res):.1%} · {time.time() - t:.0f}초")
        for lab in ("버그", "개선 요청"):
            sub = [r for r in res if r["label"] == lab]
            print(f"   정답 {lab} {len(sub)}건 → 예측 {dict(Counter(r['pred'] for r in sub))}")
        for c in ("높음", "중간", "낮음"):
            sub = [r for r in res if r["confidence"] == c]
            if sub:
                print(f"   확신도 {c}: {len(sub)}건, 정답률 {sum(r['pred'] == r['label'] for r in sub) / len(sub):.0%}")
        for r in [r for r in res if r["pred"] != r["label"]][:4]:
            print(f"   ✗ 정답 {r['label']} / 예측 {r['pred']}({r['confidence']}) {r['url']} \"{r['report'][:70]}\"".replace("\n", " "))
    print(f"\n결과 파일: {out_path}")


if __name__ == "__main__":
    eval_grouping()
    if "--no-llm" not in sys.argv:
        eval_cls()
