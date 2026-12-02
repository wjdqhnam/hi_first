import json
import os
import random
import sys

# 부품을 조합해 제보를 만들고 정답은 조합한 부품에서 계산 (본 세트와 홀드아웃은 서로 다른 부품을 씀)
EVAL = os.path.dirname(os.path.abspath(__file__))
DATASETS = os.path.join(EVAL, "datasets")
RESULTS = os.path.join(EVAL, "results")
sys.path.insert(0, os.path.dirname(EVAL))
from analysis import analyzer  # noqa: E402

SIZES = {"cls": (200, 60), "ext": (150, 40), "score": (120, 30), "link": (120, 30)}


def part(bank, holdout):
    # 부품 목록의 앞 70%는 본 세트, 나머지는 홀드아웃 전용
    cut = max(1, round(len(bank) * 0.7))
    return bank[cut:] if holdout and bank[cut:] else bank[:cut]


# ---------- 공통 부품 ----------
# (원문 표현, 환경 정답 후보, 환경 점수, 환경 점수 허용값, 플랫폼)
ENVS = [
    ("아이폰 iOS 17", ["아이폰", "iOS 17"], 2, [], "iOS"), ("윈도우 11", ["윈도우 11"], 2, [], "Windows"),
    ("갤럭시 S23 안드로이드 14", ["갤럭시 S23", "안드로이드 14"], 2, [], "Android"), ("크롬 120 웹", ["크롬 120", "크롬"], 2, [], "Web"),
    ("macOS 14 맥북", ["macOS 14", "맥북"], 2, [], "macOS"), ("Windows 10", ["Windows 10"], 2, [], "Windows"),
    ("아이폰", ["아이폰"], 1, [], "iOS"), ("맥북", ["맥북"], 1, [], "macOS"), ("갤럭시 S23", ["갤럭시 S23"], 1, [2], "Android"),
    ("iPhone 15 iOS 18", ["iPhone 15", "iOS 18"], 2, [], "iOS"), ("안드로이드 13", ["안드로이드 13"], 2, [], "Android"),
    ("엣지 브라우저", ["엣지"], 1, [], "Web"), ("윈도우 PC", ["윈도우"], 1, [], "Windows"), ("아이패드 iPadOS 17", ["아이패드", "iPadOS 17"], 2, [], "iOS"),
    ("픽셀 8 Android 14", ["픽셀 8", "Android 14"], 2, [], "Android"), ("사파리 웹", ["사파리"], 1, [], "Web"),
]
# (원문 표현, 정규화 버전)
VERS = [("앱 3.4.2", "3.4.2"), ("v3.3.1", "3.3.1"), ("버전 3.4.1", "3.4.1"), ("WorkHub 3.4.0", "3.4.0"), ("3.4 버전", "3.4.0"),
        ("앱 버전 3.3.3", "3.3.3"), ("3.2.0", "3.2.0"), ("앱 3.3.2", "3.3.2"), ("ver 3.4.2", "3.4.2"), ("앱은 3.1.0", "3.1.0")]
# (조건절, 재현 절차 정답)
CLAUSES = [
    ("결재 문서를 열면", ["결재 문서 열기"]), ("출근 버튼을 누르면", ["출근 버튼 누름"]),
    ("일정 탭 → 새 일정 → 저장을 누르면", ["일정 탭", "새 일정", "저장 누름"]), ("메신저에서 파일을 보내면", ["메신저 파일 전송"]),
    ("회의실 예약 화면에서 날짜를 누르면", ["회의실 예약 화면 진입", "날짜 누름"]), ("주소록에서 이름을 검색하면", ["주소록 이름 검색"]),
    ("휴가 신청서를 작성하고 제출을 누르면", ["휴가 신청서 작성", "제출 누름"]), ("게시판에 글을 쓰고 등록하면", ["게시판 글 작성", "등록"]),
    ("보고서 메뉴 > 내보내기 > 엑셀을 고르면", ["보고서 메뉴", "내보내기", "엑셀 선택"]), ("프로필 사진을 바꾸면", ["프로필 사진 변경"]),
    ("화상회의에 들어가면", ["화상회의 입장"]), ("설문을 끝까지 작성하고 제출하면", ["설문 작성", "제출"]),
    ("전자서명 등록 화면에서 서명을 그리고 저장하면", ["전자서명 등록 화면 진입", "서명 그리기", "저장"]), ("근태 수정 요청을 보내면", ["근태 수정 요청 전송"]),
    ("공지사항을 열면", ["공지사항 열기"]), ("메신저 채팅방을 나갔다가 다시 들어가면", ["채팅방 나가기", "다시 들어가기"]),
    ("결재선을 지정하고 상신을 누르면", ["결재선 지정", "상신 누름"]), ("PDF 첨부를 열면", ["PDF 첨부 열기"]),
    ("일정을 길게 눌러 다른 날로 옮기면", ["일정 길게 누름", "다른 날로 이동"]), ("알림 설정에서 메신저 알림을 끄면", ["알림 설정 진입", "메신저 알림 끔"]),
]
# (증상, 결과 점수, 결과 점수 허용값, 심각도, 심각도 허용값)
SYMPTOMS = [
    ("앱이 바로 꺼져요", 2, [], 2, []), ("계속 로딩만 돼요", 2, [], 2, []), ("입력한 내용이 전부 사라져요", 2, [], 2, []),
    ("하얀 화면만 나와요", 2, [], 2, [1]), ("글자가 깨져서 보여요", 2, [], 1, []), ("저장이 안 돼요", 2, [1], 1, [2]),
    ("아무 반응이 없어요", 2, [1], 1, [2]), ("버튼 글자가 살짝 겹쳐 보여요", 2, [], 0, [1]),
    ("안 돼요", 1, [2], 1, []), ("이상해요", 1, [], 1, [0]), ("실패해요", 1, [2], 1, []), ("앱이 멈춰서 응답이 없어요", 2, [], 2, []),
    ("아이콘 위치가 조금 어긋나 보여요", 2, [], 0, [1]),
]
EVIDENCE = [("", 0), ("", 0), ("", 0), (" '일시적인 오류가 발생했습니다'라고 떠요.", 2), (" 오류 코드 E-502가 나와요.", 2),
            (" 화면 캡처 첨부할게요.", 2), (" 'Network Error' 문구가 보여요.", 2)]
SCOPES = [("", 0, []), ("", 0, []), ("", 0, []), (" 팀원들도 똑같대요.", 1, []), (" 우리 팀 전체가 그래요.", 1, []),
          (" 다른 팀들도 다 그렇대요.", 2, [1]), (" 전 직원이 같은 증상이에요.", 2, [])]
FREQ_PHRASES = {"언급 없음": [("", [])], "매번": [(" 매번 그래요.", []), (" 할 때마다 그래요.", []), (" 자꾸 그래요.", ["가끔"])],
                "가끔": [(" 가끔 그래요.", []), (" 종종 그래요.", []), (" 몇 번 그랬어요.", [])],
                "한 번": [(" 아까 한 번 그랬어요.", []), (" 오늘 한 번만 그랬어요.", []), (" 방금 한 번 그랬어요.", [])]}
WORK_PHRASES = {"언급 없음": [("", [])],
                "업무 중단": [(" 그래서 결재를 못 올리고 있어요.", []), (" 일을 아예 못 하고 있어요.", []), (" 출근 처리를 못 하고 있어요.", [])],
                "업무 지연": [(" 보고가 계속 늦어지고 있어요.", []), (" 처리가 한참 걸려요.", []), (" 마감이 밀리고 있어요.", [])],
                "우회 가능": [(" 일단 웹으로 우회해서 쓰고 있어요.", []), (" 껐다 켜면 되긴 해요.", []), (" 다른 메뉴로 하면 되긴 해요.", [])]}
FREQ_W = [("언급 없음", 4), ("매번", 2), ("가끔", 1), ("한 번", 1)]
WORK_W = [("언급 없음", 4), ("업무 중단", 1), ("업무 지연", 1), ("우회 가능", 1)]


def pick(rng, phrases, weights, holdout):
    value = rng.choices([v for v, _ in weights], [w for _, w in weights])[0]
    text, alt = rng.choice(part(phrases[value], holdout))
    return text, value, alt
# 수작업 사례의 재현 빈도·업무 영향 정답 (원문 일부로 찾음)
HAND_FW = {"매번 그래요": ("매번", [], "언급 없음"), "LTE로 바뀔 때마다": ("매번", [], "언급 없음"), "자꾸 꺼져요. 일을 못": ("매번", ["가끔"], "업무 중단"),
           "전 직원이 로그인을 못": ("언급 없음", [], "업무 중단"), "지각 처리돼요": ("언급 없음", [], "업무 중단"), "월말 보고서를 못 내고": ("언급 없음", [], "업무 중단")}
PREFIX = ["", "", "", "@bug-helper ", "혹시 ", "안녕하세요, 영업팀입니다. ", "급해요ㅠㅠ ", "저기요 ", "제보합니다. "]
SUFFIX = ["", "", "", " 확인 부탁드려요!", " ㅠㅠ", " 😭", " 빨리 봐 주세요.", " 왜 그런 걸까요"]
OFF = [  # WorkHub와 무관한 문제
    ("컴퓨터가 갑자기 블루스크린이 떠요", "무관"), ("와이파이가 자꾸 끊겨요", "무관"), ("프린터로 인쇄가 안 돼요", "무관"),
    ("윈도우 업데이트하고 나서 PC가 엄청 느려요", "무관"), ("모니터 화면이 계속 깜빡여요", "무관"), ("노트북 충전이 안 돼요", "무관"),
    ("회사 메일 비밀번호를 잊어버렸어요", "무관"), ("키보드 한영 전환이 안 돼요", "무관"),
]
BOUNDARY = [  # (문장, 정답, 허용)
    ("WorkHub 켜 두면 PC가 엄청 느려져요", "관련", []), ("인터넷이 끊겨서 메신저가 안 돼요", "무관", ["불명"]),
    ("키보드 한영 전환이 안 돼요", "불명", ["무관"]), ("WorkHub에서만 한글 입력이 안 돼요", "관련", []),
    ("회사 VPN 연결이 안 돼요", "무관", []), ("WorkHub 설치하려는데 윈도우가 막아요", "관련", ["불명"]),
    ("휴대폰 배터리가 너무 빨리 닳아요", "불명", ["무관"]), ("WorkHub 알림 소리가 안 나요", "관련", []),
]
UNSURE = ["갑자기 화면이 멈췄어요", "자꾸 튕겨요", "로딩이 너무 길어요", "아까부터 계속 오류 나요"]  # 어떤 프로그램인지 불명


def evidence_for(rng, sym):
    # 사소한 표시 문제에는 오류 문구가 붙지 않도록 함
    return ("", 0) if sym[3] == 0 else rng.choice(EVIDENCE)


def wrap(rng, text, prefixes=PREFIX, suffixes=SUFFIX):
    return (rng.choice(prefixes) + text + rng.choice(suffixes)).strip()


# ---------- 분류 ----------
INQ_TARGETS = ["결재선 저장", "부재 설정", "메신저 알림 끄기", "비밀번호 변경", "주소록 내보내기", "일정 공유", "서명 이미지 등록",
               "상태 메시지 바꾸기", "휴가 잔여 일수 확인", "다크 모드 켜기", "앱 업데이트", "PC와 모바일 동시 로그인", "외부인 일정 초대",
               "첨부파일 최대 용량 확인", "결재 위임 설정", "회의실 예약 취소", "메신저 대화 백업", "근태 기록 조회"]
INQ_TPL = ["{t} 어떻게 하나요?", "{t} 메뉴는 어디 있나요?", "{t} 가능한가요?", "{t} 방법 아시는 분 계신가요?", "{t} 하려면 어디로 들어가야 해요?",
           "{t} 관련 정책이 어떻게 되나요?", "{t} 하는 법 좀 알려 주세요"]
REQ_WANTS = ["일정 반복 설정", "결재 문서 일괄 승인", "메시지 예약 전송", "읽음 확인 끄기", "회의록 자동 저장", "구글 캘린더 연동",
             "주소록 즐겨찾기", "근태 월별 통계", "결재 문서 템플릿 저장", "알림 받는 시간대 설정", "다크 모드", "글자 크기 조절",
             "메신저 메시지 고정", "휴가 일정 팀 캘린더 자동 표시", "파일 미리보기 확대", "출퇴근 기록 엑셀 다운로드"]
REQ_TPL = ["{w} 기능이 있으면 좋겠어요", "{w} 기능 추가해 주세요", "{w} 되게 해 주실 수 있을까요?", "{w} 꼭 만들어 주세요",
           "{w} 기능 생기면 정말 편할 것 같아요", "다음 업데이트에 {w} 넣어 주세요"]
AMBIG = [  # (문장, 정답, 허용, 메모)
    ("결재 알림이 너무 많이 와요", "개선 요청", ["버그"], "정상 동작인지 오류인지 애매"),
    ("업데이트하고 메뉴 위치가 바뀌어서 결재함을 못 찾겠어요", "문의", ["개선 요청"], "위치 질문 + 변경 불만"),
    ("로그인할 때마다 인증번호를 다시 받으라고 나오는데 정상인가요?", "문의", ["버그"], "정상 여부 질문"),
    ("메신저 글씨가 너무 작아서 잘 안 보여요", "개선 요청", ["버그"], "표시 문제처럼 보이지만 설정 요청"),
    ("휴가 신청하면 팀장님께 알림이 안 가는 것 같아요. 원래 안 가는 건가요?", "버그", ["문의"], "기능 오류 의심 + 질문"),
    ("결재 문서를 PDF로 저장하는 메뉴가 없어졌어요", "버그", ["문의"], "있던 메뉴가 사라짐"),
    ("화상회의 녹화 기능은 언제 생기나요?", "문의", ["개선 요청"], "출시 일정 질문"),
    ("일정 초대 수락하면 내 캘린더에 두 번 들어가요. 저만 그런가요?", "버그", [], "질문 꼬리가 붙은 버그"),
]
BLANK = ["앱이 이상해요", "그거 좀 봐 주세요", "이거 왜 이래요?", "확인 좀 부탁드려요", "또 그래요", "@bug-helper", "어제부터 이상함",
         "이거 맞나요?", "ㅠㅠ", "뭔가 잘못된 것 같아요", "저만 그런가요?", "도와주세요"]
EN_BUG = ["App crashes when I open 결재 문서", "로그인 is not working since this morning", "Push notification 이 계속 안 와요",
          "When I upload a file it says error", "메신저 freezes after I send a photo"]
EN_REQ = ["Please add a dark mode option", "메신저에 message scheduling 기능 추가해 주세요", "It would be nice to export 근태 to Excel"]


def make_cls(rng, n, holdout):
    out, C = [], lambda r, l, acc=(), diff="easy", note="": out.append({"report": r, "label": l, "acceptable": list(acc), "difficulty": diff, "note": note})
    clauses, syms = part(CLAUSES, holdout), part(SYMPTOMS, holdout)
    targets, itpl, wants, rtpl, blanks = part(INQ_TARGETS, holdout), part(INQ_TPL, holdout), part(REQ_WANTS, holdout), part(REQ_TPL, holdout), part(BLANK, holdout)
    q = {"버그": round(n * .38), "문의": round(n * .25), "개선 요청": round(n * .25)}
    q["빈값"] = n - sum(q.values())
    ambig = part(AMBIG, holdout)
    for _ in range(round(n * .08)):
        a = rng.choice(ambig)
        C(wrap(rng, a[0]), a[1], a[2], "hard", a[3])
    q["버그"] -= len(out)
    for _ in range(q["버그"]):
        c, sym = rng.choice(clauses)[0], rng.choice(syms)
        s = sym[0]
        kind = rng.random()
        if kind < .15:
            C(wrap(rng, f"{c} {s}. 원래 이런 건가요?"), "버그", ["문의"], "hard", "질문 형태지만 이상 동작")
        elif kind < .25:
            C(wrap(rng, f"{c} {s}. 해결 방법 있나요?"), "버그", ["문의"], "hard", "방법 질문 + 이상 동작")
        elif kind < .32:
            C(f"A: {c} {s}\nB: 저도 그래요\nA: 확인 부탁드려요", "버그", [], "medium", "스레드형")
        elif kind < .37:
            C(rng.choice(EN_BUG), "버그", [], "medium", "한영 혼용")
        elif kind < .42:
            C(wrap(rng, f"원래 되던 {rng.choice(['결재선 저장', '메신저 검색', '일정 알림', '출근 체크 버튼'])}이 어제부터 안 돼요"), "버그", ["문의"], "hard", "되던 기능이 사라짐")
        else:
            C(wrap(rng, f"{c} {s}.{evidence_for(rng, sym)[0]}"), "버그")
    for _ in range(q["문의"]):
        t = rng.choice(targets)
        if rng.random() < .15:
            C(wrap(rng, f"{t} 기능은 원래 없는 건가요?"), "문의", ["개선 요청"], "hard", "가능 여부 질문")
        else:
            C(wrap(rng, rng.choice(itpl).format(t=t)), "문의")
    for _ in range(q["개선 요청"]):
        w = rng.choice(wants)
        k = rng.random()
        if k < .15:
            C(wrap(rng, f"{w} 기능이 없어서 너무 불편해요. 만들어 주세요"), "개선 요청", [], "hard", "불편 호소지만 원래 없는 기능")
        elif k < .25:
            C(wrap(rng, f"{w} 가능한가요? 안 되면 추가해 주세요"), "개선 요청", ["문의"], "hard", "질문 + 요청")
        elif k < .3:
            C(rng.choice(EN_REQ), "개선 요청", [], "medium", "한영 혼용")
        else:
            C(wrap(rng, rng.choice(rtpl).format(w=w)), "개선 요청")
    for _ in range(q["빈값"]):
        C(wrap(rng, rng.choice(blanks), PREFIX[:4], SUFFIX[:3]), "빈값", [], "medium")
    return out


# ---------- 추출 ----------
HIDDEN = [("근태 메뉴가 안 열려요", ["근태 메뉴 열기"]), ("결재함이 안 열려요", ["결재함 열기"]), ("메신저 로그인이 안 돼요", ["메신저 로그인"]),
          ("일정 저장이 안 돼요", ["일정 저장"]), ("주소록 동기화가 안 돼요", ["주소록 동기화"]), ("첨부파일 다운로드가 실패해요", ["첨부파일 다운로드"]),
          ("화상회의 입장이 안 돼요", ["화상회의 입장"]), ("출근 체크가 안 돼요", ["출근 체크"]), ("결재 서명이 저장이 안 돼요", ["결재 서명 저장"]),
          ("공지사항 첨부가 안 열려요", ["공지사항 첨부 열기"])]
def make_ext(rng, n, holdout):
    out = []
    envs, vers, clauses, syms = part(ENVS, holdout), part(VERS, holdout), part(CLAUSES, holdout), part(SYMPTOMS, holdout)
    for i in range(n):
        e, v, (c, steps), s = rng.choice(envs), rng.choice(vers), rng.choice(clauses), rng.choice(syms)[0]
        has_e, has_v = rng.random() < .8, rng.random() < .7
        env_txt, ver_txt = e[0] if has_e else "", v[0] if has_v else ""
        gold_env, gold_ver, forbid, tags = (e[1] if has_e else []), (v[1] if has_v else ""), [], []
        k = i % 11
        if k == 10:
            hid, steps = rng.choice(part(HIDDEN, holdout))
            lead = ", ".join(x for x in [env_txt, ver_txt] if x)
            body, tags = (f"{lead}에서 " if lead else "") + hid, ["행동이 숨은 문장"]
        elif k == 0 and has_e:
            body = f"{c} {s}. 환경: {env_txt}" + (f" / {ver_txt}" if has_v else "")
        elif k == 1:
            body, gold_env, gold_ver, tags = f"iOS 17인데 {c} {s}", ["iOS 17"], "", ["OS 버전만 있음"]
        elif k == 2:
            body, gold_env, gold_ver, tags = f"윈도우 11, 앱 3.4.1… 아 확인해 보니 3.4.2네요. {c} {s}", ["윈도우 11"], "3.4.2", ["버전 정정"]
        elif k == 3:
            body, gold_env, forbid, tags = f"크롬 말고 엣지에서 {c} {s}", ["엣지"], ["크롬"], ["부정한 환경"]
            gold_ver = ""
        elif k == 4:
            body, gold_env, forbid, tags = f"예전 아이폰에선 괜찮았는데 지금 쓰는 갤럭시 S23에서 {c} {s}", ["갤럭시 S23"], ["아이폰"], ["이전 기기 언급"]
            gold_ver = ""
        elif k == 5 and has_e:
            body, tags = f"A: {c} {s}\nB: 어떤 기기세요?\nA: {env_txt}" + (f", {ver_txt}요" if has_v else "요"), ["스레드형"]
        elif k == 6:
            lead = ", ".join(x for x in [env_txt, ver_txt] if x)
            body, steps, tags = (f"{lead}에서 " if lead else "") + f"앱 켜 두기만 했는데 {s}", [], ["행동 없음"]
        else:
            lead = ", ".join(x for x in [env_txt, ver_txt] if x)
            body = f"{lead}에서 {c} {s}" if lead else f"{c} {s}"
        out.append({"report": wrap(rng, body), "env": gold_env, "env_forbid": forbid, "app_version": gold_ver, "steps": steps, "tags": tags})
    return out


# ---------- 채점 ----------
INQ_SCORE = [  # (문장, target, question, context, alt)
    ("{t} 어떻게 하나요?", 2, 2, 0, {}), ("{t} 방법 알려 주세요. 내일 출장이라 미리 해 둬야 해서요.", 2, 2, 2, {}),
    ("{t} 가능한가요? 고객사 요청이 있어서요.", 2, 2, 2, {}), ("{area} 쪽 뭐 하나 물어봐도 되나요?", 1, 0, 0, {}),
    ("{area} 관련해서 궁금한 게 있어요", 1, 1, 0, {"question": [0]}), ("{t} 메뉴는 어디 있나요?", 2, 2, 0, {}),
]
AREAS = ["결재", "메신저", "일정", "근태", "주소록", "게시판"]
REQ_SCORE = [  # (문장, target, pain, expected, benefit, scope, alt)
    ("{w} 기능이 있으면 좋겠어요.", 2, 0, 2, 0, 0, {}),
    ("{w} 기능 추가해 주세요. 지금은 하나하나 손으로 하느라 매일 20분씩 걸려요.", 2, 2, 2, 0, 0, {"benefit": [2]}),
    ("{w} 기능 만들어 주세요. 매번 따로 정리하느라 번거로워요. 팀장급 전원이 쓸 거예요.", 2, 2, 2, 2, 2, {"scope": [1], "pain": [1]}),
    ("{w} 되게 해 주세요. 불편해요.", 2, 1, 2, 0, 0, {}), ("{area} 좀 좋게 개선해 주세요.", 1, 0, 1, 0, 0, {"expected": [0]}),
    ("{w} 기능이 필요해요. 인사팀이 매달 수작업으로 옮기고 있어서 그 시간이 줄어들어요.", 2, 2, 2, 2, 1, {}),
]


def make_score(rng, n, holdout):
    out = []
    envs, vers, clauses, syms = part(ENVS, holdout), part(VERS, holdout), part(CLAUSES, holdout), part(SYMPTOMS, holdout)
    targets, wants = part(INQ_TARGETS, holdout), part(REQ_WANTS, holdout)
    for i in range(n):
        k = i % 20
        if k < 11:  # 버그
            e, v, (c, steps), sym = rng.choice(envs), rng.choice(vers), rng.choice(clauses), rng.choice(syms)
            has_e, has_v, has_c = rng.random() < .6, rng.random() < .55, rng.random() < .85
            ev, sc = evidence_for(rng, sym), rng.choice(SCOPES)
            lead = ", ".join(x for x in [e[0] if has_e else "", v[0] if has_v else ""] if x)
            core = f"{c} {sym[0]}" if has_c else sym[0]
            fq, wk = pick(rng, FREQ_PHRASES, FREQ_W, holdout), pick(rng, WORK_PHRASES, WORK_W, holdout)
            if sym[3] == 0 and wk[1] == "업무 중단":
                wk = ("", "언급 없음", [])  # 사소한 표시 문제가 업무를 막는 문장은 만들지 않음
            report = (f"{lead}에서 {core}" if lead else core) + "." + ev[0] + fq[0] + sc[0] + wk[0]
            metrics = {"env": e[2] if has_e else 0, "version": 2 if has_v else 0, "steps": (2 if len(steps) > 1 else 1) if has_c else 0,
                       "result": sym[1], "evidence": ev[1]}
            res_alt = sorted(set(sym[2]) | ({2} if ev[1] == 2 and sym[1] == 1 else set()))
            alt = {k2: v2 for k2, v2 in [("env", e[3] if has_e else []), ("result", res_alt), ("severity", sym[4]), ("scope", sc[2]), ("frequency", fq[2]), ("work_impact", wk[2])] if v2}
            dk = []
            if k == 10 and not has_v:  # 모름 답글
                report += "\n앱 버전은 잘 모르겠어요"
                dk = ["version"]
            out.append({"report": report, "label": "버그", "ext": {"environment": e[0] if has_e else "", "app_version": v[1] if has_v else "", "steps": steps if has_c else []},
                        "metrics": metrics, "severity": sym[3], "scope": sc[1], "alt": alt, "service_related": "관련", "service_alt": [], "dont_know": dk,
                        "kind": "버그+모름 답글" if dk else "버그", "frequency": fq[1], "work_impact": wk[1]})
        elif k < 14:  # 무관·불명·경계
            if k == 11:
                txt, sr, alt_sr = rng.choice(OFF)[0], "무관", []
            elif k == 12:
                txt, sr, alt_sr = rng.choice(UNSURE), "불명", ["관련"]
            else:
                txt, sr, alt_sr = rng.choice(part(BOUNDARY, holdout))
            freq = ("매번", ["가끔"]) if "자꾸" in txt else ("언급 없음", [])
            out.append({"report": wrap(rng, txt), "label": "버그", "ext": {"environment": "", "app_version": "", "steps": []},
                        "frequency": freq[0], "metrics": {"env": 0, "version": 0, "steps": 0, "result": 2, "evidence": 0}, "severity": 1, "scope": 0,
                        "alt": {"result": [1], "severity": [0, 2], "env": [1], "steps": [1], **({"frequency": freq[1]} if freq[1] else {})}, "service_related": sr, "service_alt": alt_sr, "dont_know": [],
                        "kind": {"무관": "앱 무관", "불명": "관련 여부 불명"}.get(sr, "앱 관련 경계") if k < 13 else "관련 여부 경계"})
        elif k < 17:  # 문의
            tpl, tg, qu, cx, alt = rng.choice(INQ_SCORE)
            out.append({"report": tpl.format(t=rng.choice(targets), area=rng.choice(AREAS)), "label": "문의", "ext": {"environment": "", "app_version": "", "steps": []},
                        "metrics": {"target": tg, "question": qu, "context": cx}, "severity": 0, "scope": 0, "alt": alt,
                        "service_related": "관련", "service_alt": [], "dont_know": [], "kind": "문의"})
        else:  # 개선 요청
            tpl, tg, pa, ex, be, scp, alt = rng.choice(REQ_SCORE)
            out.append({"report": tpl.format(w=rng.choice(wants), area=rng.choice(AREAS)), "label": "개선 요청", "ext": {"environment": "", "app_version": "", "steps": []},
                        "metrics": {"target": tg, "pain": pa, "expected": ex, "benefit": be}, "severity": 0, "scope": scp, "alt": alt,
                        "service_related": "관련", "service_alt": [], "dont_know": [], "kind": "개선 요청"})
    return out


# ---------- 이슈 연결 ----------
# 이슈별 (증상 표현들, 맞는 환경 플랫폼)
ISSUE_SYM = {
    "BUG-101": ["로그인 버튼을 누르면 바로 앱이 꺼져요", "로그인 직후 앱이 강제 종료돼요", "로그인하자마자 앱이 튕겨요"],
    "BUG-102": ["80MB 동영상을 첨부하면 업로드에 실패해요", "60MB 넘는 파일은 첨부하면 업로드 실패라고 떠요", "100MB 도면 파일이 업로드가 안 돼요"],
    "BUG-103": ["푸시 알림이 30분씩 늦게 와요", "메신저 알림이 한참 지나서야 와요", "알림이 늦게 도착해요"],
    "BUG-104": ["다크 모드 켜면 결재 문서 글자가 안 보여요", "다크 모드에서 결재 문서 글씨가 검은 바탕에 묻혀서 안 보여요"],
    "BUG-105": ["결재 버튼 누르면 흰 화면만 나와요", "결재 버튼 클릭하면 하얀 화면으로 바뀌어요"],
    "BUG-106": ["엑셀로 내보내면 한글이 전부 깨져요", "보고서를 엑셀로 내보내기 하면 한글이 다 깨져 있어요"],
    "BUG-107": ["화상회의 중 화면 공유를 누르면 앱이 멈춰요", "화면 공유 시작하면 프로그램이 응답 없음이 돼요"],
    "BUG-108": ["사진을 첨부하면 앱이 꺼져요", "갤러리에서 사진 고르면 앱이 종료돼요"],
    "BUG-109": ["홈 화면 위젯 일정이 갱신이 안 돼요", "위젯에 일정이 며칠째 업데이트가 안 돼요"],
    "BUG-110": ["통합 검색하면 첨부파일 안의 내용은 검색이 안 돼요", "검색해도 첨부파일 내용은 안 나와요"],
    "BUG-111": ["재부팅하면 자동 로그인이 풀려요", "컴퓨터 껐다 켜면 매번 다시 로그인해야 해요"],
}
FR_TXT = {"FR-201": ["일정을 매주 반복되게 설정하고 싶어요", "매월 반복 일정 기능 추가해 주세요"],
          "FR-202": ["다크 모드 지원해 주세요", "어두운 테마 쓸 수 있게 해 주세요"],
          "FR-203": ["결재 문서를 여러 건 한 번에 승인하게 해 주세요", "결재 일괄 승인 기능이 필요해요"],
          "FR-204": ["메신저 메시지 예약 전송 기능 추가해 주세요", "메시지를 정해진 시간에 보내는 기능 있으면 좋겠어요"]}
NO_LINK_BUG = ["엑셀로 내보내면 숫자가 날짜로 바뀌어요", "일정 시간이 9시간씩 밀려서 보여요", "메신저 프로필 사진이 안 바뀌어요",
               "게시판 글 수정이 안 돼요", "근태 기록에서 퇴근 시간이 빠져 있어요", "주소록 검색 결과가 두 번씩 나와요",
               "회의실 예약하면 다른 시간으로 잡혀요", "설문 결과 그래프가 안 보여요"]
NO_LINK_REQ = ["메신저에 이모티콘 반응 기능 추가해 주세요", "근태 통계를 월별로 보고 싶어요", "주소록 즐겨찾기 기능 만들어 주세요"]
INQ_NO = ["결재선 저장은 어떻게 하나요?", "부재 설정 어디서 해요?", "앱 버전은 어디서 확인해요?", "외부 사람도 일정에 초대할 수 있나요?"]
KIND_NAME = {"confirm": "환경 일치(확정)", "nonenv": "환경 없음(후보)", "mismatch": "플랫폼 불일치", "nolink": "알려지지 않은 버그",
             "fr": "개선 요청 일치", "req_no": "새 개선 요청", "inq": "일반 문의", "inq_known": "알려진 증상 문의", "multi": "이슈 2개"}
ENV_BY_PLAT = {p: [e for e in ENVS if e[4] == p] for p in sorted({e[4] for e in ENVS})}


def make_link(rng, n, holdout):
    issues = {i["id"]: i for i in analyzer.ISSUES}
    vers = part(VERS, holdout)
    out = []

    def add(report, label, env_txt, ver, links):
        out.append({"report": wrap(rng, report, PREFIX[:6], SUFFIX[:4]), "label": label, "ext": {"environment": env_txt, "app_version": ver, "steps": []}, "links": links,
                    "kind": KIND_NAME[kind]})

    kinds = ["confirm"] * 5 + ["nonenv"] * 2 + ["mismatch"] * 2 + ["nolink"] * 2 + ["fr"] * 2 + ["req_no", "inq", "inq_known", "multi"]
    for i in range(n):
        kind = kinds[i % len(kinds)]
        bid = rng.choice(list(ISSUE_SYM))
        it = issues[bid]
        sym = rng.choice(part(ISSUE_SYM[bid], holdout))
        v = rng.choice(vers)
        if kind == "confirm":
            e = rng.choice(part(ENV_BY_PLAT[rng.choice(it["platforms"])], holdout) or ENV_BY_PLAT[it["platforms"][0]])
            if bid == "BUG-105":
                e = next(x for x in ENVS if "크롬" in x[0])
            if bid == "BUG-108":
                e = rng.choice([x for x in ENVS if "14" in x[0] and x[4] == "Android"])
            add(f"{e[0]}, {v[0]}에서 {sym}", "버그", e[0], v[1], [{"id": bid, "status": "확정"}])
        elif kind == "nonenv":
            add(sym, "버그", "", "", [{"id": bid, "status": "any" if len(it["platforms"]) == 5 else "후보"}])
        elif kind == "mismatch":
            others = [p for p in ENV_BY_PLAT if p not in it["platforms"]]
            if not others:
                add(sym, "버그", "", "", [{"id": bid, "status": "any"}])
                continue
            e = rng.choice(ENV_BY_PLAT[rng.choice(others)])
            add(f"{e[0]}, {v[0]}에서 {sym}", "버그", e[0], v[1], [])
        elif kind == "nolink":
            e = rng.choice(ENVS)
            add(f"{e[0]}에서 {rng.choice(part(NO_LINK_BUG, holdout))}", "버그", e[0], "", [])
        elif kind == "fr":
            fid = rng.choice(list(FR_TXT))
            add(rng.choice(part(FR_TXT[fid], holdout)), "개선 요청", "", "", [{"id": fid, "status": "확정"}])
        elif kind == "req_no":
            add(rng.choice(part(NO_LINK_REQ, holdout)), "개선 요청", "", "", [])
        elif kind == "inq":
            add(rng.choice(part(INQ_NO, holdout)), "문의", "", "", [])
        elif kind == "inq_known":
            e = rng.choice(ENV_BY_PLAT[it["platforms"][0]])
            if bid == "BUG-105":
                e = next(x for x in ENVS if "크롬" in x[0])
            if bid == "BUG-108":
                e = next(x for x in ENVS if x[0] == "갤럭시 S23 안드로이드 14")
            add(f"{e[0]}인데 {sym}. 알려진 문제인가요?", "문의", e[0], "", [{"id": bid, "status": "확정"}])
        else:
            b2 = rng.choice([b for b in ISSUE_SYM if b != bid and set(issues[b]["platforms"]) & set(it["platforms"])] or [bid])
            if b2 == bid:
                add(sym, "버그", "", "", [{"id": bid, "status": "any"}])
                continue
            p = rng.choice(sorted(set(issues[b2]["platforms"]) & set(it["platforms"])))
            e = rng.choice(ENV_BY_PLAT[p])
            if "BUG-105" in (bid, b2):
                e = next(x for x in ENVS if "크롬" in x[0])
            if "BUG-108" in (bid, b2):
                e = next(x for x in ENVS if x[0] == "갤럭시 S23 안드로이드 14")
            add(f"{e[0]}, {v[0]}인데 {sym}. 그리고 {rng.choice(ISSUE_SYM[b2])}", "버그", e[0], v[1],
                [{"id": bid, "status": "확정"}, {"id": b2, "status": "확정"}])
    return out


def dedupe(items, seen):
    out = []
    for it in items:
        if it["report"] not in seen:
            seen.add(it["report"])
            out.append(it)
    return out


def load(name):
    p = os.path.join(DATASETS, name)
    return [json.loads(l) for l in open(p, encoding="utf-8")] if os.path.exists(p) else []


def build(task, maker):
    n_main, n_hold = SIZES[task]
    seen = set()
    # 기존에 손으로 만든 사례를 먼저 넣고 부족분을 생성 (중복 문장은 버리고 다시 생성)
    hand_main, hand_hold = load(f"{task}_eval.jsonl"), load(f"{task}_holdout.jsonl")
    for x in hand_main + hand_hold:
        seen.add(x["report"])
    sets = {}
    for name, hand, n, holdout, seed in [("main", hand_main, n_main, False, 7), ("holdout", hand_hold, n_hold, True, 99)]:
        rng, items, tries = random.Random(seed), [], 0
        while len(items) < n - len(hand) and tries < 50:
            items += dedupe(maker(rng, n - len(hand) - len(items), holdout), seen)
            tries += 1
        rows = hand + items[:n - len(hand)]
        hand_reports = {h["report"] for h in hand}
        for x in rows:
            x["source"] = "수작업" if x["report"] in hand_reports else "생성"
            if task == "score":
                hit = next((v for k, v in HAND_FW.items() if k in x["report"]), None)
                if hit and x["source"] == "수작업":
                    x["frequency"], x["work_impact"] = hit[0], hit[2]
                    if hit[1]:
                        x["alt"] = {**x["alt"], "frequency": hit[1]}
                x.setdefault("frequency", "언급 없음")
                x.setdefault("work_impact", "언급 없음")
            if task == "score":
                x.setdefault("kind", x["label"])
                if x["label"] == "빈값":
                    x["service_alt"] = ["불명"]
            elif task == "link":
                x.setdefault("kind", "기존 수작업 사례")
        if task == "score":
            for x in rows:
                x.setdefault("service_related", "관련")
                x.setdefault("service_alt", [])
                x.setdefault("dont_know", [])
        sets[name] = [{**x, "id": f"{task}L{'h' if holdout else ''}-{i + 1:03d}"} for i, x in enumerate(rows)]
    for name, rows in sets.items():
        fn = f"{task}_large{'_holdout' if name == 'holdout' else ''}.jsonl"
        with open(os.path.join(DATASETS, fn), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    return sets


if __name__ == "__main__":
    for task, maker in [("cls", make_cls), ("ext", make_ext), ("score", make_score), ("link", make_link)]:
        s = build(task, maker)
        main_r, hold_r = {r["report"] for r in s["main"]}, {r["report"] for r in s["holdout"]}
        assert not main_r & hold_r, "본 세트와 홀드아웃 문장 중복"
        assert len(main_r) == len(s["main"]) and len(hold_r) == len(s["holdout"]), "세트 안 중복"
        print(task, "본", len(s["main"]), "홀드아웃", len(s["holdout"]))
