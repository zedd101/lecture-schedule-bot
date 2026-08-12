# lecture-schedule-bot

강의 일정이 흩어져 있는 3개 소스(Google Calendar · Gmail · 운영 Google Sheet)를 매일 아침 자동으로
대조해서, **일정 불일치**(시간·장소·회차·누락)와 **사전 준비 알림**(숙소 예약, 전날 이동, 계정·장비 준비)을
Slack으로 보내는 봇이다.

## 왜 만들었나

강의가 몰리면 세 소스가 각자 갱신되면서 어긋나기 시작한다. 도입 전 한 번 수동으로 대조해봤더니
시간 불일치 11건, 강의장이 서로 뒤바뀐 경우 4건이 나왔고, 지방 강의 숙소가 D-6까지 미확정으로
방치돼 있었다 (→ [docs/크로스체크-샘플.md](docs/크로스체크-샘플.md)).

사람이 매일 세 곳을 눈으로 대조하는 건 지속 불가능하다. 봇이 대신 한다.

## 구조 — 3단계 파이프라인

```
launchd (매일 07:30 KST)
  └─ src/run-schedule-check.sh                      오케스트레이터
       ├─ 1단계  collect.py        Calendar/Gmail/Sheets API → data/*.json    (LLM 비용 0)
       ├─ 2단계  claude -p         3소스 대조·판정 → data/check_result.json    (유일한 LLM 구간)
       └─ 3단계  build_payload.py  → Slack Block Kit → Webhook 전송            (LLM 비용 0)
```

설계상 핵심은 **수집·전송은 일반 코드가, 판단만 LLM이** 한다는 것이다. API 수집과 Slack 서식
조립까지 LLM에 맡기면 비용이 새고 서식 오류가 생긴다.

2단계 출력은 JSON 스키마로 고정하고, 필수 키가 빠지면 재시도 → 상위 모델 에스컬레이션 →
그래도 실패하면 Slack으로 실패 알림을 보낸다. 사람이 안 봐도 매일 결과가 나오게 만든 부분이다.

상세 규칙과 다이어그램은 [docs/PRD.md](docs/PRD.md).
코드를 고칠 때 지켜야 할 것들은 [CLAUDE.md](CLAUDE.md)에 정리해뒀다 — 스키마 계약처럼
한 곳만 고치면 조용히 깨지는 지점들이 있다.

## 판정 항목

| 카테고리 | 내용 |
|---|---|
| 오늘·내일 브리핑 | 시간·장소·주소를 시트/캘린더 양쪽 값으로 병기 |
| 불일치 | 시간, 장소(건물·층까지), 회차/제목, 한쪽에만 존재 |
| 리드타임 | 숙소 D-7, 전날 이동 D-1, 계정·장비 D-3, 이메일 마감 약속 |
| 이메일 액션 | 미회신 요청, 반송(DSN) 반복, 확정 대기 |

반복 패턴(예: 전 회차에 걸친 동일한 30분 차이)은 하나로 묶어 보고한다. 알림이 쏟아지면
아무도 안 읽기 때문이다.

## 설치

[docs/설치가이드.md](docs/설치가이드.md) 참고. 요약하면:

```bash
# 1. Google OAuth 셋업 후 최초 1회 인증 (브라우저 열림)
uv run src/collect.py --auth-only

# 2. 환경변수 작성
cp .env.example .env.local

# 3. Slack 전송 없이 검증
bash src/run-schedule-check.sh --dry-run

# 4. 정상 실행
bash src/run-schedule-check.sh
```

세 소스 모두 **하나의 OAuth 토큰**(readonly 스코프 3개)으로 접근한다. 봇이 일정·메일을 수정하는
일은 없다.

## 환경변수

| 키 | 용도 |
|---|---|
| `SLACK_WEBHOOK_URL` | 알림을 보낼 Slack Incoming Webhook |
| `SHEET_ID` | 운영 스프레드시트 ID |
| `SHEET_GID` | 대상 시트 탭 gid (기본 0) |
| `HOME_BASE` | 거주 지역 — 원거리 판정 기준 (기본 "서울") |
| `LOOKAHEAD_DAYS` | 캘린더 조회 범위 (기본 14) |
| `EMAIL_LOOKBACK_DAYS` | 이메일 조회 범위 (기본 7) |
| `COUNTERPART_DOMAINS` | 거래처 도메인 (쉼표 구분, 선택) |

시크릿은 `.env.local`에, Google OAuth 파일은 `secrets/`에 둔다 — 둘 다 커밋 대상이 아니다.
거래처 별칭 테이블(`data/aliases.json`)도 마찬가지다.

## 라이선스

MIT
