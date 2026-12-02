# 버그 제보 봇

Slack으로 들어온 버그 제보를 AI가 분류·채점하고, 담당자가 관리 웹에서 Jira 등록·반려를 처리합니다. Slack은 제보와 질문 답변 창구로만 씁니다.
봇과 관리 웹은 같은 DB(`data/bot.sqlite3`)를 함께 씁니다.

## 폴더

| 폴더 | 하는 일 |
|---|---|
| `bot/` | Slack 이벤트 받기, 분석 카드·질문, 작업 대기열 (`slack_manifest.yaml`은 Slack 앱 설정) |
| `analysis/` | AI 분석(분류·추출·채점·이슈 연결), Claude 호출, 개인정보 가림 |
| `connectors/` | Slack·Jira API 호출, Jira에서 알려진 이슈 읽기 |
| `storage/` | SQLite 저장소 (제보, 작업, 처리 기록, 계정, 묶음) |
| `web/` | 관리 웹 서버, 로그인, 화면(`static/`) |
| `tools/` | 직접 실행하는 관리 명령 (계정 만들기, Jira 초기 데이터) |
| `evaluation/` | AI 정확도 평가 (`datasets/` 가상 평가 데이터, 실제 공개 버그 수집·평가 스크립트) |
| `tests/` | 기능 시험 (가짜 Slack·Jira로 전체 흐름 확인) |
| `data/` | DB, 알려진 이슈·릴리스 원본, 담당자 수정 기록(`feedback.jsonl`) |

## 준비

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env      # 값을 채워 넣기 (.env는 커밋되지 않음)
```

`.env`에 넣는 값 (키·토큰은 코드에 쓰지 않고 모두 환경변수로 관리)

| 이름 | 용도 |
|---|---|
| `CLAUDE_API_KEY` | AI 분석 (`config.toml`의 `backend = "api"`일 때) |
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_SIGNING_SECRET` | Slack 봇 |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_TOKEN` | 실제 Jira를 쓸 때만 (`mode = "real"`) |

회사별 설정(접수 채널, Jira 프로젝트, 반려 사유 등)은 `config.toml`에 있습니다.

## 실행

```
python run_bot.py     # 창 1: Slack 봇 ("Socket Mode 연결됨"이 보이면 정상)
python run_web.py     # 창 2: 관리 웹 → http://localhost:8100
```

관리 웹 계정 만들기 (분류 담당자 명단도 이 계정으로 관리):

```
python tools\create_user.py create-user 아이디 --slack U0123ABCD --role admin
```

Slack에서 `/bug-admin check`로 Slack, LLM, 담당자, Jira 연결 상태를 한 번에 확인합니다.

## 시험과 평가

```
python tests\test_slack_flow.py   # Slack 흐름 (가짜 Slack·Jira)
python tests\test_ready.py        # 실제 연결 전 점검
python tests\test_triage.py       # 같은 문제 묶기·담당자 수정
python tests\test_cascade_fuzz.py # 무작위 조작 반복 + 불변 조건 검사
python tests\test_race_targeted.py # 동시 처리 경합 시나리오
python evaluation\run_eval.py --task cls --ver v4 --data cls_large.jsonl
```

`evaluation/datasets/`의 평가 데이터는 직접 만든 가상 제보입니다(실제 개인정보 없음).

### 실제 공개 버그 데이터 (레포에 포함하지 않음)

Firefox(Mozilla Bugzilla)와 VS Code(GitHub Issues)의 공개 버그는 저장소에 올리지 않았습니다. 아래 명령으로 직접 내려받습니다.

```
python evaluation\fetch_real.py          # evaluation/datasets/real/에 저장
python evaluation\eval_real.py --no-llm  # 규칙만 평가 (--no-llm 빼면 AI 평가, API 사용량 발생)
```

평가 결과(`evaluation/results/`)도 원문이 담겨 있어 올리지 않습니다.

## Slack 앱 권한

권한을 바꾸면 api.slack.com/apps → 앱 → **App Manifest**에 `bot/slack_manifest.yaml`을 붙여넣고 저장한 뒤
**Install App → Reinstall to Workspace**를 눌러야 적용됩니다.

## 실제 Jira 연결

1. https://id.atlassian.com/manage-profile/security/api-tokens 에서 API 토큰 발급 → `.env`에 `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_TOKEN`
2. `config.toml`의 `[jira]`에서 `mode = "real"`, `project`
3. `/bug-admin check`로 실제 이슈 유형 이름을 확인하고 다르면 `issue_types`를 바꿈
4. 알려진 이슈를 Jira에 처음 올릴 때: `python tools\seed_jira.py`
