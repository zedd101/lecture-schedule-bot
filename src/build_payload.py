"""3단계 — check_result.json → Slack Block Kit payload (결정론적 조립, LLM 비용 0)

Slack 서식을 LLM에 맡기지 않는다 (운영 교훈: 서식·이스케이프 오류가 잦다).
Block Kit 제약: section text 3,000자, 블록 50개.

레이아웃 규칙:
  - 항목 = 제목 줄(*굵게*) + em-space 들여쓴 `◦` 서브불릿 (일반 공백은 Slack이 접음)
  - 카테고리 사이 divider
  - 심각도는 큰 원 이모지 대신 카테고리 그룹(🚨/👀)으로 구분
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

AGENT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = AGENT_DIR / "data"
KST = ZoneInfo("Asia/Seoul")

REQUIRED_KEYS = {"today_briefing", "discrepancies", "lead_time_alerts", "email_actions"}
MAX_TEXT = 2900   # 3,000자 제약에 여유분
MAX_ITEM = 600    # 항목 하나의 상한 (모델이 장문을 뱉어도 메시지가 무너지지 않게)
WEEKDAYS = "월화수목금토일"
SUB = " ◦ "  # em space + 서브불릿 (일반 공백은 Slack이 접는다)
KIND_LABEL = {
    "lodging": "숙소",
    "move_prev_day": "전날 이동",
    "accounts": "클로드 계정",
    "laptops": "노트북",
    "deadline": "마감 약속",
}
FIELD_LABEL = {
    "time": "시간",
    "place": "장소",
    "title": "제목",
    "missing_calendar": "캘린더에 없음",
    "missing_sheet": "시트에 없음",
}


def fmt_date(iso: str | None) -> str:
    """'2026-07-06' → '7/6(월)'. 파싱 실패 시 원문 유지."""
    if not iso:
        return "?"
    try:
        d = dt.date.fromisoformat(iso)
        return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"
    except ValueError:
        return iso


def trunc(s: str | None, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:MAX_TEXT]}}


def packed_sections(title: str, items: list[str], sep: str = "\n") -> list[dict]:
    """제목 섹션 + 항목들을 3,000자 제약에 맞춰 항목 경계에서만 나눠 담는다."""
    if not items:
        return []
    blocks: list[dict] = [section(f"*{title}*")]
    cur = ""
    for it in items:
        it = it[:MAX_ITEM]
        if cur and len(cur) + len(sep) + len(it) > MAX_TEXT:
            blocks.append(section(cur))
            cur = it
        else:
            cur = f"{cur}{sep}{it}" if cur else it
    if cur.strip():
        blocks.append(section(cur))
    return blocks


def main() -> None:
    result_path = DATA_DIR / "check_result.json"
    payload_path = DATA_DIR / "slack_payload.json"
    try:
        result = json.loads(result_path.read_text())
    except Exception as e:
        sys.exit(f"오류: check_result.json 읽기 실패 — {e}")
    missing = REQUIRED_KEYS - result.keys()
    if missing:
        sys.exit(f"오류: check_result.json 필수 키 누락 — {sorted(missing)}")

    today = dt.datetime.now(KST)
    header = f"🗓️ 일정 체크 — {today.month}/{today.day}({WEEKDAYS[today.weekday()]})"

    disc_all = result["discrepancies"]
    high = sorted([d for d in disc_all if d.get("severity") == "high"], key=lambda x: x.get("date", ""))
    med = sorted([d for d in disc_all if d.get("severity") != "high"], key=lambda x: x.get("date", ""))
    leads_all = sorted(result["lead_time_alerts"], key=lambda x: x.get("d_minus", 99))
    mails_all = result["email_actions"]

    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": header}}
    ]

    # ----- 요약 카운트 (헤더 바로 아래, 한눈에 규모 파악) -----
    summary_bits = []
    if high:
        summary_bits.append(f"🚨 긴급 {len(high)}")
    if med:
        summary_bits.append(f"👀 확인 {len(med)}")
    if leads_all:
        summary_bits.append(f"⏰ 준비 {len(leads_all)}")
    if mails_all:
        summary_bits.append(f"📬 메일 {len(mails_all)}")
    if summary_bits:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": "  ·  ".join(summary_bits)}
        ]})

    # ----- 수집 실패 소스 경고 (부분 실패 시에도 발송하되 명시 — PRD 7장) -----
    try:
        status = json.loads((DATA_DIR / "collect_status.json").read_text())
        failed = [k for k, ok in status.items() if not ok]
        if failed:
            blocks.append(section(f"⚠️ 수집 실패 소스: {', '.join(failed)} — 아래 결과는 불완전할 수 있음"))
    except FileNotFoundError:
        pass

    blocks.append({"type": "divider"})

    # ----- 오늘/내일 일정 -----
    briefing = []
    for b in result["today_briefing"]:
        org = (b.get("org") or "").strip()
        # 모델이 만든 더미 항목("강의 없음" 등) 방어
        if not org or "없음" in org:
            continue
        times = b.get("time_calendar") or b.get("time_sheet") or "시간 미상"
        conflict = (
            " ⚠️ 시간 상이"
            if b.get("time_calendar") and b.get("time_sheet") and b["time_calendar"] != b["time_sheet"]
            else ""
        )
        place = " · ".join(filter(None, [b.get("place"), b.get("address")]))
        line = f"{SUB}*{times}* {org}{conflict} — {trunc(place, 80) or '장소 미상'}"
        if b.get("notes"):
            line += f"\n  _{trunc(b['notes'], 120)}_"
        briefing.append(line)
    if briefing:
        blocks += packed_sections("📅 오늘·내일 일정", briefing)
    else:
        blocks.append(section("*📅 오늘·내일 일정*\n 강의 없음"))

    blocks.append({"type": "divider"})

    # ----- 불일치: 제목 줄 + ◦ 서브불릿 -----
    def disc_item(d: dict) -> str:
        date = fmt_date(d.get("date"))
        field = FIELD_LABEL.get(d.get("field", ""), d.get("field", ""))
        sv, cv = (d.get("sheet_value") or "").strip(), (d.get("calendar_value") or "").strip()
        lines = [f"*{date} {d['org']}* · {field}"]
        if d.get("field") == "missing_sheet":
            lines.append(f"{SUB}캘린더에만 있음: 「{trunc(cv, 80)}」")
        elif d.get("field") == "missing_calendar":
            lines.append(f"{SUB}시트에만 있음: 「{trunc(sv, 80)}」")
        elif len(sv) + len(cv) <= 40:
            lines.append(f"{SUB}시트 `{sv or '없음'}` ↔ 캘린더 `{cv or '없음'}`")
        else:
            lines.append(f"{SUB}시트: {trunc(sv, 80) or '없음'}")
            lines.append(f"{SUB}캘린더: {trunc(cv, 80) or '없음'}")
        if d.get("email_evidence"):
            lines.append(f"{SUB}근거: {trunc(d['email_evidence'], 100)}")
        if d.get("action"):
            lines.append(f"{SUB}조치: {trunc(d['action'], 120)}")
        return "\n".join(lines)

    if high:
        blocks += packed_sections(f"🚨 지금 확인 — 긴급 {len(high)}건", [disc_item(d) for d in high], sep="\n\n")
        blocks.append({"type": "divider"})
    if med:
        blocks += packed_sections(f"👀 확인 필요 — {len(med)}건", [disc_item(d) for d in med], sep="\n\n")
        blocks.append({"type": "divider"})
    if not disc_all:
        blocks.append(section("✅ 시트↔캘린더 불일치 없음"))
        blocks.append({"type": "divider"})

    # ----- 사전 준비: D-순, 할 일 중심 한 줄 -----
    leads = []
    for a in leads_all:
        kind = KIND_LABEL.get(a.get("kind", ""), a.get("kind", ""))
        d_minus = a.get("d_minus", "?")
        d_tag = f"`D-{d_minus}`" + (" *오늘!*" if d_minus == 0 else "")
        # action(할 일)을 우선 표시 — status(근거)와 대개 중복되므로 action이 있으면 그것만
        todo = trunc(a.get("action") or a.get("status"), 140)
        leads.append(f"{SUB}{d_tag} *{fmt_date(a.get('date'))} {a['org']}* · {kind} — {todo}")
    if leads:
        blocks += packed_sections(f"⏰ 사전 준비 — {len(leads)}건", leads)
        blocks.append({"type": "divider"})

    # ----- 이메일 액션 -----
    mails = []
    for m in mails_all:
        due = f" _(기한 {fmt_date(m['due'])})_" if m.get("due") else ""
        item = f"*{trunc(m.get('counterpart'), 50)}*{due}\n{SUB}{trunc(m['action'], 200)}"
        mails.append(item)
    if mails:
        blocks += packed_sections(f"📬 이메일 액션 — {len(mails)}건", mails, sep="\n\n")

    # 내용이 하나도 없을 때
    if all(b.get("type") in ("header", "context", "divider") for b in blocks):
        blocks.append(section("✅ 불일치·준비 항목 없음"))

    # 연속·말단 divider 정리 (빈 카테고리로 divider가 겹칠 때)
    cleaned: list[dict] = []
    for b in blocks:
        if b.get("type") == "divider" and (not cleaned or cleaned[-1].get("type") == "divider"):
            continue
        cleaned.append(b)
    if cleaned and cleaned[-1].get("type") == "divider":
        cleaned.pop()

    payload = {"text": header, "blocks": cleaned[:50]}
    payload_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"payload 생성: {payload_path} (블록 {len(payload['blocks'])}개)")


if __name__ == "__main__":
    main()
