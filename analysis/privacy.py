import re

# 순서 중요: 토큰·주민번호를 전화번호보다 먼저 가림
# 한글도 단어 글자라 \b는 "010-1234-5678로"처럼 조사가 붙으면 경계를 못 찾음 → 숫자 앞뒤만 확인
RULES = [
    ("토큰", r"\b(?:xox[abposr]-[\w-]+|sk-ant-[\w-]+|AKIA[0-9A-Z]{16}|ghp_\w{20,})|Bearer\s+[\w.\-]+"),
    ("주민번호", r"(?<!\d)\d{6}-?[1-4]\d{6}(?!\d)"),
    ("이메일", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"),
    ("전화번호", r"(?<!\d)01[016789][- .]?\d{3,4}[- .]?\d{4}(?!\d)"),
    ("카드번호", r"(?<!\d)\d{4}[- ]\d{4}[- ]\d{4}[- ]\d{4}(?!\d)"),
]


def mask(text, extra=()):
    found = []
    for name, pat in [*RULES, *extra]:
        text, n = re.subn(pat, f"[{name}]", text)
        found += [name] * n
    return text, found


if __name__ == "__main__":
    t, f = mask("연락처 010-1234-5678, kim@corp.co.kr, 900101-1234567, 토큰 xoxb-1-abc, 앱 3.4.2 윈도우 11 2025-11-24")
    assert "010" not in t and "kim@" not in t and "900101" not in t and "xoxb" not in t, t
    assert "3.4.2" in t and "2025-11-24" in t, t
    emp = [("사번", r"(?<![A-Za-z0-9])[A-Z]\d{5}(?!\d)")]
    t, f = mask("사번 A12345 입니다", emp)
    assert t == "사번 [사번] 입니다" and f == ["사번"], t
    # 조사가 바로 붙은 경우
    t, f = mask("010-1111-2222로 연락, kim@corp.co.kr로 메일, 900101-1234567이고, 사번은 B54321입니다", emp)
    assert t == "[전화번호]로 연락, [이메일]로 메일, [주민번호]이고, 사번은 [사번]입니다", t
    print("privacy ok")
