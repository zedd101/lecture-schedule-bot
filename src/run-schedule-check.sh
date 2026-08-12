#!/bin/bash
# ============================================================
# 강의 일정 크로스체크·사전 준비 알림 (macOS) — 3단계 파이프라인
# launchd가 매일 07:30에 실행
#
#   1단계 수집 (Python)   : Calendar/Gmail/Sheets API → data/*.json (LLM 비용 0)
#   2단계 매칭 (sonnet)   : 3소스 대조·판정 → data/check_result.json
#                           스키마 검증 실패 시 재시도 → opus 에스컬레이션
#   3단계 조립·전송       : build_payload.py → curl → Slack Webhook
#
# 사용법:
#   bash run-schedule-check.sh              # 정상 실행
#   bash run-schedule-check.sh --dry-run    # Slack 전송/마커 기록 생략
# ============================================================
set -euo pipefail

# ----- 경로 설정 -----
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT_DIR="$(dirname "$SCRIPT_DIR")"                 # 프로젝트 루트
DATA_DIR="$AGENT_DIR/data"
LOG_DIR="$DATA_DIR/logs"
MARKER="$DATA_DIR/last_run.txt"
CALENDAR_PATH="$DATA_DIR/calendar.json"
EMAILS_PATH="$DATA_DIR/emails.json"
SHEET_PATH="$DATA_DIR/sheet.json"
RESULT_PATH="$DATA_DIR/check_result.json"
PAYLOAD_PATH="$DATA_DIR/slack_payload.json"
PROMPT_PATH="$SCRIPT_DIR/match-check-prompt.md"
# 거래처 별칭 테이블 (선택). 없어도 동작하며, 있으면 2단계 프롬프트가 읽는다.
ALIASES_PATH="$DATA_DIR/aliases.json"
# launchd는 PATH가 최소라 전체 경로가 필요하다. 본인 환경에 맞게 바꾸거나 env로 재정의한다.
CLAUDE_BIN="${CLAUDE_BIN:-$HOME/.local/bin/claude}"
UV_BIN="${UV_BIN:-$HOME/.local/bin/uv}"

# ----- 모델 티어링 -----
# 일정 매칭은 고난도 판단(캘린더·메일·시트 3원 대조)이라 상위 모델 + effort high를 쓴다.
# 비용이 부담되면 MATCH_MODEL=sonnet 등 env로 재정의한다.
MATCH_MODEL="${MATCH_MODEL:-claude-opus-4-8}"      # 대조·판정 (고난도 판단)
ESCALATE_MODEL="${ESCALATE_MODEL:-claude-opus-4-8}"  # 스키마 검증 재실패 시 재시도
MATCH_EFFORT="${MATCH_EFFORT:-high}"               # 추론 강도

mkdir -p "$LOG_DIR"

# ----- .env / .env.local 로드 (.env.local 우선) -----
for ENV_FILE in "$AGENT_DIR/.env" "$AGENT_DIR/.env.local"; do
    if [[ -f "$ENV_FILE" ]]; then
        set -a
        # shellcheck disable=SC1090
        source "$ENV_FILE"
        set +a
    fi
done
if [[ -z "${SLACK_WEBHOOK_URL:-}" || -z "${SHEET_ID:-}" ]]; then
    echo "오류: SLACK_WEBHOOK_URL / SHEET_ID 필요. $AGENT_DIR/.env.local 확인." >&2
    exit 1
fi
HOME_BASE="${HOME_BASE:-서울}"

# ----- 과금 회피 규칙 -----
# ANTHROPIC_API_KEY가 있으면 구독 대신 API 토큰 과금으로 전환되므로 강제 해제.
unset ANTHROPIC_API_KEY

DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1

TODAY=$(date +%Y-%m-%d)

# ----- 오늘 이미 성공했으면 종료 (재부팅 시 중복 발송 방지) -----
if [[ $DRY_RUN -eq 0 && -f "$MARKER" ]] && [[ "$(tr -d '[:space:]' < "$MARKER")" == "$TODAY" ]]; then
    echo "오늘($TODAY) 일정 체크는 이미 발송됨. 종료."
    exit 0
fi

# ----- 헤더용 오늘 날짜: 예) 7/4(토) -----
WEEKDAYS=(월 화 수 목 금 토 일)
m=$(date +%m); d=$(date +%d)
TODAY_DISPLAY="${m#0}/${d#0}(${WEEKDAYS[$(( $(date +%u) - 1 ))]})"

# ----- 실패 시 Slack 오류 알림 -----
notify_fail() {
    curl -fsS -X POST -H "Content-Type: application/json" \
        --data "{\"text\": \":warning: 일정 체크 실패 ($TODAY): ${1}. 로그: data/logs/\"}" \
        "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
}
trap 'notify_fail "스크립트 ${LINENO}행에서 오류"' ERR

# ----- 1단계: 수집 (LLM 비용 0, 부분 실패 허용) -----
echo "1단계: 수집 (Calendar/Gmail/Sheets)"
rm -f "$RESULT_PATH" "$PAYLOAD_PATH"
"$UV_BIN" run --project "$AGENT_DIR" "$SCRIPT_DIR/collect.py" 2>&1 | tee "$LOG_DIR/$TODAY-collect.log"

# ----- 2단계: 매칭·검증 (sonnet → 스키마 검증 실패 시 opus) -----
result_valid() {
    [[ -f "$RESULT_PATH" ]] && python3 - "$RESULT_PATH" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    raise SystemExit(1)
required = {"today_briefing", "discrepancies", "lead_time_alerts", "email_actions"}
raise SystemExit(0 if required <= data.keys() else 1)
PY
}

run_match() {
    local model=$1 log_suffix=$2
    local prompt
    prompt=$(< "$PROMPT_PATH")
    prompt=${prompt//\{\{TODAY\}\}/$TODAY_DISPLAY}
    prompt=${prompt//\{\{CALENDAR_PATH\}\}/$CALENDAR_PATH}
    prompt=${prompt//\{\{EMAILS_PATH\}\}/$EMAILS_PATH}
    prompt=${prompt//\{\{SHEET_PATH\}\}/$SHEET_PATH}
    prompt=${prompt//\{\{RESULT_PATH\}\}/$RESULT_PATH}
    prompt=${prompt//\{\{ALIASES_PATH\}\}/$ALIASES_PATH}
    prompt=${prompt//\{\{HOME_BASE\}\}/$HOME_BASE}
    printf '%s' "$prompt" | "$CLAUDE_BIN" -p \
        --model "$model" \
        --effort "$MATCH_EFFORT" \
        --allowedTools "Read,Write" \
        --max-turns 15 \
        --output-format json > "$LOG_DIR/$TODAY-$log_suffix.json"
}

echo "2단계: 매칭·검증 ($MATCH_MODEL)"
# run_match 뒤 `|| true`: CLI 하드 실패(API 연결 거부 등 transient)도 set -e로 즉사하지 않고
# 아래 result_valid 재시도 체인이 흡수한다 (실제 발송 누락을 겪고 추가한 방어).
run_match "$MATCH_MODEL" "match" || true
if ! result_valid; then
    echo "매칭 실패(스키마 위반 또는 CLI 오류) — 30초 후 ${MATCH_MODEL}로 1회 재시도"
    sleep 30
    rm -f "$RESULT_PATH"
    run_match "$MATCH_MODEL" "match-retry" || true
fi
if ! result_valid; then
    echo "재시도 실패 — ${ESCALATE_MODEL}로 에스컬레이션"
    sleep 30
    rm -f "$RESULT_PATH"
    run_match "$ESCALATE_MODEL" "match-escalate" || true
fi
if ! result_valid; then
    echo "오류: check_result.json 생성 실패. 로그: $LOG_DIR/$TODAY-match*.json" >&2
    notify_fail "매칭 실패 — 스키마 위반 또는 CLI 오류 (opus 에스컬레이션까지 실패)"
    exit 1
fi

# ----- 3단계: payload 조립 (결정론적) + 전송 -----
echo "3단계: Slack payload 조립"
"$UV_BIN" run --project "$AGENT_DIR" "$SCRIPT_DIR/build_payload.py"

if [[ $DRY_RUN -eq 1 ]]; then
    echo "[dry-run] payload 생성 완료: $PAYLOAD_PATH (Slack 전송·마커 기록 생략)"
    exit 0
fi

curl -fsS -X POST -H "Content-Type: application/json; charset=utf-8" \
    --data @"$PAYLOAD_PATH" "$SLACK_WEBHOOK_URL" > /dev/null

printf '%s' "$TODAY" > "$MARKER"
echo "일정 체크 발송 완료."
