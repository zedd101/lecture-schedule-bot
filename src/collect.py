"""1단계 수집기 — Google Calendar / Gmail / Sheets → data/*.json

세 소스를 하나의 OAuth 토큰(readonly 스코프)으로 읽는다. LLM 비용 0.

사용법:
    uv run src/collect.py --auth-only   # 최초 1회 브라우저 인증만 수행
    uv run src/collect.py               # 3개 소스 수집 (부분 실패 허용)

산출물:
    data/calendar.json   오늘 ~ D+LOOKAHEAD_DAYS 이벤트
    data/emails.json     최근 EMAIL_LOOKBACK_DAYS일 강의 관련 스레드
    data/sheet.json      운영 시트 rows (헤더 자동 탐지)
    data/collect_status.json  소스별 성공 여부 (2·3단계가 참조)
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

AGENT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = AGENT_DIR / "data"
SECRETS_DIR = AGENT_DIR / "secrets"
KST = ZoneInfo("Asia/Seoul")

SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
]

# 강의 관련 스레드 필터 — 키워드 또는 주요 상대처 도메인에 걸리면 수집.
# 도메인 목록은 거래처 정보라 코드에 두지 않는다. .env.local의 COUNTERPART_DOMAINS(쉼표 구분)로 설정.
GMAIL_KEYWORDS = "강의 OR 특강 OR 출강 OR 교육 OR 교안 OR 세미나 OR 숙소"


def load_env() -> dict:
    """.env → .env.local 순차 로드 (.env.local 우선). 셸 파이프라인과 동일 규칙."""
    env: dict[str, str] = {}
    for name in (".env", ".env.local"):
        p = AGENT_DIR / name
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    env[k.strip()] = v.strip()
    env = {**env, **{k: v for k, v in os.environ.items() if k in env or k.startswith(("SHEET_", "HOME_", "LOOKAHEAD", "EMAIL_", "COUNTERPART_"))}}
    return env


def get_credentials() -> Credentials:
    creds_path = SECRETS_DIR / "credentials.json"
    token_path = SECRETS_DIR / "token.json"
    creds: Credentials | None = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not creds_path.exists():
                sys.exit(
                    f"오류: {creds_path} 없음. GCP에서 OAuth 클라이언트(데스크톱 앱)를 만들어 "
                    "내려받으세요. 절차: docs/설치가이드.md 1장"
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), SCOPES)
            creds = flow.run_local_server(port=0)  # 브라우저 인증 (최초 1회)
        SECRETS_DIR.mkdir(exist_ok=True)
        token_path.write_text(creds.to_json())
    return creds


def collect_calendar(creds: Credentials, lookahead_days: int) -> dict:
    service = build("calendar", "v3", credentials=creds)
    now = dt.datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    result = service.events().list(
        calendarId="primary",
        timeMin=now.isoformat(),
        timeMax=(now + dt.timedelta(days=lookahead_days)).isoformat(),
        singleEvents=True,
        orderBy="startTime",
        maxResults=250,
    ).execute()
    events = [
        {
            "summary": e.get("summary", ""),
            "start": e["start"].get("dateTime") or e["start"].get("date"),
            "end": e["end"].get("dateTime") or e["end"].get("date"),
            "all_day": "date" in e["start"],
            "location": e.get("location"),
            "description": (e.get("description") or "")[:500],
            "status": e.get("status"),
        }
        for e in result.get("items", [])
        if e.get("status") != "cancelled"
    ]
    return {"collected_at": dt.datetime.now(KST).isoformat(), "range_days": lookahead_days, "events": events}


def _decode_body(payload: dict) -> str:
    """메일 본문에서 text/plain 파트를 찾아 앞부분만 반환."""
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "ignore")
    for part in payload.get("parts", []) or []:
        text = _decode_body(part)
        if text:
            return text
    return ""


def collect_gmail(creds: Credentials, lookback_days: int, domains: list[str]) -> dict:
    service = build("gmail", "v1", credentials=creds)
    query = f"newer_than:{lookback_days}d ({GMAIL_KEYWORDS})"
    if domains:  # 거래처 도메인이 설정돼 있으면 키워드에 안 걸린 스레드도 건진다
        domain_q = " OR ".join(f"from:{d} OR to:{d}" for d in domains)
        query = f"newer_than:{lookback_days}d (({GMAIL_KEYWORDS}) OR {domain_q})"
    resp = service.users().threads().list(userId="me", q=query, maxResults=40).execute()
    threads = []
    for t in resp.get("threads", []):
        detail = service.users().threads().get(userId="me", id=t["id"], format="full").execute()
        messages = []
        for m in detail.get("messages", []):
            headers = {h["name"].lower(): h["value"] for h in m["payload"].get("headers", [])}
            messages.append({
                "date": headers.get("date"),
                "from": headers.get("from"),
                "to": headers.get("to"),
                "subject": headers.get("subject"),
                "body_head": _decode_body(m["payload"])[:1500],
            })
        threads.append({"thread_id": t["id"], "messages": messages})
    return {"collected_at": dt.datetime.now(KST).isoformat(), "query": query, "threads": threads}


def collect_sheet(creds: Credentials, sheet_id: str, gid: str) -> dict:
    service = build("sheets", "v4", credentials=creds)
    meta = service.spreadsheets().get(spreadsheetId=sheet_id).execute()
    title = next(
        (s["properties"]["title"] for s in meta["sheets"] if str(s["properties"]["sheetId"]) == str(gid)),
        meta["sheets"][0]["properties"]["title"],
    )
    values = service.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"'{title}'!A1:Z400"
    ).execute().get("values", [])

    # 헤더 행 자동 탐지: "기업명"과 "일정"이 함께 나오는 행
    header_idx = next(
        (i for i, row in enumerate(values) if "기업명" in row and "일정" in row), None
    )
    if header_idx is None:
        raise RuntimeError("시트에서 헤더 행(기업명/일정)을 찾지 못함 — 시트 구조 변경 여부 확인 필요")
    header = values[header_idx]
    rows = []
    for row in values[header_idx + 1:]:
        rec = {header[i]: v for i, v in enumerate(row) if i < len(header) and header[i].strip()}
        # 일정 컬럼이 날짜 형식인 행만 (하단의 보조강사 출근표 등 잡동사니 제외)
        if re.match(r"20\d{2}[./-]\d{1,2}[./-]\d{1,2}", rec.get("일정", "")):
            rows.append(rec)
    return {"collected_at": dt.datetime.now(KST).isoformat(), "sheet_title": title, "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--auth-only", action="store_true", help="OAuth 인증만 수행하고 종료")
    args = parser.parse_args()

    env = load_env()
    creds = get_credentials()
    if args.auth_only:
        print("인증 완료: secrets/token.json 저장됨")
        return

    DATA_DIR.mkdir(exist_ok=True)
    domains = [d.strip() for d in env.get("COUNTERPART_DOMAINS", "").split(",") if d.strip()]
    status: dict[str, bool] = {}
    jobs = {
        "calendar": lambda: collect_calendar(creds, int(env.get("LOOKAHEAD_DAYS", "14"))),
        "gmail": lambda: collect_gmail(creds, int(env.get("EMAIL_LOOKBACK_DAYS", "7")), domains),
        "sheet": lambda: collect_sheet(creds, env["SHEET_ID"], env.get("SHEET_GID", "0")),
    }
    for name, job in jobs.items():
        try:
            payload = job()
            (DATA_DIR / f"{name if name != 'gmail' else 'emails'}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2)
            )
            n = len(payload.get("events") or payload.get("threads") or payload.get("rows") or [])
            print(f"{name}: {n}건 수집")
            status[name] = True
        except Exception as e:  # 부분 실패 허용 — 남은 소스로 진행 (PRD 7장)
            print(f"{name} 수집 실패: {e}", file=sys.stderr)
            status[name] = False

    (DATA_DIR / "collect_status.json").write_text(json.dumps(status, ensure_ascii=False))
    if not any(status.values()):
        sys.exit("오류: 세 소스 모두 수집 실패")


if __name__ == "__main__":
    main()
