import json
import os
import shutil
import subprocess
import tempfile
import uuid
from types import SimpleNamespace

# Claude Code 헤드리스 모드(claude -p)로 호출하는 클라이언트. API 요금 대신 Claude Code 구독 사용량을 씀
# anthropic 클라이언트의 messages.create와 같은 모양으로 답을 돌려줘서 analyzer.call_json을 그대로 쓸 수 있음
CLI = shutil.which("claude") or "claude"
WORKDIR = os.path.join(tempfile.gettempdir(), "bug_service_cc")  # 프로젝트 CLAUDE.md가 끼어들지 않도록 빈 폴더에서 실행


def make_client(backend, api_key=""):
    if backend == "claude_code":
        return ClaudeCodeClient()
    import anthropic
    if not api_key:
        raise SystemExit(".env에 CLAUDE_API_KEY가 비어 있습니다.")
    return anthropic.Anthropic(api_key=api_key)


class ClaudeCodeClient:
    def __init__(self, timeout=180):
        self.timeout, self.messages = timeout, self
        os.makedirs(WORKDIR, exist_ok=True)

    def create(self, model, messages, output_config, system, tools=None, **_):
        sys_text = "\n\n".join(b["text"] for b in system) if isinstance(system, list) else system
        schema = output_config["format"]["schema"]
        if tools:
            sys_text += "\n\n" + tool_guide(tools)
            schema = tool_schema(tools, schema)
        content = to_content(messages)
        out, usage, stop = self.run(model, sys_text, content, schema)
        if tools and stop != "refusal" and not out.get("tool_calls") and out.get("answer") is None:
            # 도구 호출도 최종 답도 비어 있으면 한 번 더 요청
            nudge = {"type": "text", "text": "방금 응답은 tool_calls와 answer가 모두 비어 있었다. 더 확인할 것이 있으면 tool_calls에 도구 호출을 넣고, 아니면 answer를 반드시 채워라."}
            out, more, stop = self.run(model, sys_text, content + [nudge], schema)
            usage = {k: usage.get(k, 0) + more.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
        u = SimpleNamespace(input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
                            cache_read_input_tokens=usage.get("cache_read_input_tokens", 0),
                            cache_creation_input_tokens=usage.get("cache_creation_input_tokens", 0))
        if stop == "refusal":
            return SimpleNamespace(stop_reason="refusal", usage=u, content=[])
        if tools and out.get("tool_calls"):
            calls = [SimpleNamespace(type="tool_use", id=f"tu_{uuid.uuid4().hex[:10]}", name=c["name"], input=c.get("input") or {})
                     for c in out["tool_calls"]]
            return SimpleNamespace(stop_reason="tool_use", usage=u, content=calls)
        final = out.get("answer") if tools else out
        if final is None:
            raise RuntimeError("헤드리스 응답에 최종 답이 없습니다.")
        return SimpleNamespace(stop_reason="end_turn", usage=u, content=[SimpleNamespace(type="text", text=json.dumps(final, ensure_ascii=False))])

    def run(self, model, system, content, schema):
        # ANTHROPIC_API_KEY가 있으면 CLI가 API 요금으로 돌기 때문에 빼고 실행 (구독 로그인 사용)
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        msg = json.dumps({"type": "user", "message": {"role": "user", "content": content}}, ensure_ascii=False)
        cmd = [CLI, "-p", "--model", model, "--tools", "", "--setting-sources", "", "--no-session-persistence",
               "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--system-prompt", system, "--json-schema", json.dumps(schema, ensure_ascii=False)]
        try:
            p = subprocess.run(cmd, input=msg, capture_output=True, text=True, encoding="utf-8", env=env, cwd=WORKDIR, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"헤드리스 호출이 {self.timeout}초 안에 끝나지 않았습니다.") from None
        res = None
        for line in p.stdout.splitlines():
            line = line.strip()
            if line.startswith("{") and '"result"' in line:
                d = json.loads(line)
                if d.get("type") == "result":
                    res = d
        if not res or res.get("is_error") or res.get("subtype") != "success":
            detail = (res or {}).get("result") or (p.stderr or p.stdout)[-300:]
            raise RuntimeError(f"헤드리스 호출 실패: {detail}")
        if res.get("stop_reason") == "refusal":
            return {}, res.get("usage", {}), "refusal"
        if res.get("structured_output") is None:
            raise RuntimeError("헤드리스 응답에 구조화 출력이 없습니다.")
        return res["structured_output"], res.get("usage", {}), "end_turn"


def to_content(messages):
    # 첫 사용자 메시지(이미지 블록 포함)는 그대로, 도구 호출·결과는 이어 붙인 글로 바꿔 한 번에 보냄
    first = messages[0]["content"]
    blocks = [{"type": "text", "text": first}] if isinstance(first, str) else list(first)
    log = []
    for m in messages[1:]:
        for b in m["content"] if isinstance(m["content"], list) else []:
            if getattr(b, "type", None) == "tool_use":
                log.append(f"- 호출: {b.name}({json.dumps(b.input, ensure_ascii=False)})")
            elif isinstance(b, dict) and b.get("type") == "tool_result":
                log.append(f"  결과{' (오류)' if b.get('is_error') else ''}: {b['content']}")
    if log:
        blocks.append({"type": "text", "text": "지금까지의 도구 호출과 결과:\n" + "\n".join(log) + "\n\n위 결과를 바탕으로 이어서 진행하라."})
    return blocks


def tool_guide(tools):
    # 모델이 도구 이름을 보고 직접 부르려다 "없는 도구" 오류로 검색을 포기하는 일이 있어 맨 앞에 못박음
    lines = ["# 도구 사용 방법 (중요)", "아래 도구는 네가 직접 호출할 수 없다. 위에서 '도구를 호출한다'고 한 것은 모두 출력 JSON의 tool_calls 칸에 적는다는 뜻이다.",
             "tool_calls에 적으면 시스템이 실행하고, 결과를 다음 입력의 '지금까지의 도구 호출과 결과'로 돌려준다.",
             "도구가 필요하면 tool_calls에 호출을 넣고 answer는 null로 둔다. 최종 답을 낼 때는 tool_calls를 빈 배열로 두고 answer를 채운다.",
             "사용할 수 있는 도구:"]
    for t in tools:
        lines.append(f"- {t['name']}: {t['description']} 입력 형식: {json.dumps(t['input_schema'], ensure_ascii=False)}")
    return "\n".join(lines)


def tool_schema(tools, final):
    return {"type": "object", "additionalProperties": False, "required": ["tool_calls", "answer"], "properties": {
        "tool_calls": {"type": "array", "items": {"type": "object", "required": ["name", "input"], "additionalProperties": False,
                                                  "properties": {"name": {"type": "string", "enum": [t["name"] for t in tools]}, "input": {"type": "object"}}}},
        "answer": {"anyOf": [{"type": "null"}, final]}}}


if __name__ == "__main__":
    tu = SimpleNamespace(type="tool_use", id="t1", name="search_known_issues", input={"keywords": ["로그인"]})
    c = to_content([{"role": "user", "content": "제보"}, {"role": "assistant", "content": [tu]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": "[]"}]}])
    assert c[0]["text"] == "제보" and "search_known_issues" in c[1]["text"] and "결과: []" in c[1]["text"], c
    s = tool_schema([{"name": "search_known_issues"}], {"type": "object"})
    assert s["properties"]["answer"]["anyOf"][1] == {"type": "object"}
    print("claude_cli ok")
