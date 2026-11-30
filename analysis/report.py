"""이벤트 기록(events)으로 퍼널 리포트를 마크다운으로 만든다 (6단계).

사용법:
    python -m analysis.report                 # 최근 30일, 화면에 출력
    python -m analysis.report --days 7 --out report.md

퍼널 단계 정의는 db/funnel.sql 하나만 쓴다 (psql로 보는 결과와 리포트가 어긋나지 않게).
리포트는 숫자만 보여주고 해석은 하지 않는다. 표본이 작으면 맨 위에 경고를 붙인다.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
FUNNEL_SQL = ROOT / "db" / "funnel.sql"
WINDOW = "now() - interval '30 days'"
SMALL_SAMPLE = 30  # 앱을 연 방문자가 이보다 적으면 비율을 조심해서 읽으라고 경고
DEFAULT_DATABASE_URL = "postgresql://bap:bap@localhost:5432/bapchingu"

JOIN_FAILED = {"full": "정원 마감", "closed": "모집 종료", "past": "지난 약속", "not_allowed": "차단 관계",
               "401": "로그인 필요"}
TABS = {"home": "홈", "find": "밥친구 찾기", "restaurants": "맛집", "meals": "내 약속", "my": "내 정보"}
SCORES = {"good": "좋았어요", "normal": "보통", "bad": "아쉬워요"}


def funnel_sql() -> str:
    sql = FUNNEL_SQL.read_text(encoding="utf-8")
    assert sql.count(WINDOW) == 1, "db/funnel.sql의 기간 조건이 바뀌었습니다"
    return sql.replace(WINDOW, "%(since)s AND occurred_at < %(until)s")


@dataclass
class Report:
    since: datetime
    until: datetime
    visitors: int = 0
    events: dict[str, int] = field(default_factory=dict)          # source -> 개수
    funnel: list[tuple] = field(default_factory=list)              # (단계, 이름, 방문자, 전체대비, 이전대비)
    join_failed: list[tuple[str, int]] = field(default_factory=list)
    tabs: list[tuple[str, int]] = field(default_factory=list)
    filters: list[tuple[str, int]] = field(default_factory=list)
    ratings: list[tuple[str, str, int]] = field(default_factory=list)  # (점수, 상태, 개수)
    minutes_to_join: float | None = None                            # 첫 방문 -> 첫 참여, 중앙값
    no_visitor_id: int = 0


def build(conn: psycopg.Connection, days: int = 30, now: datetime | None = None) -> Report:
    until = now or datetime.now(timezone.utc)
    since = until - timedelta(days=days)
    p = {"since": since, "until": until}
    rep = Report(since=since, until=until)
    q = lambda sql: conn.execute(sql, p).fetchall()  # noqa: E731

    rep.events = dict(q("SELECT source, count(*) FROM events WHERE occurred_at >= %(since)s AND occurred_at < %(until)s GROUP BY source"))
    rep.funnel = [tuple(r) for r in q(funnel_sql())]
    rep.visitors = rep.funnel[0][2] if rep.funnel else 0
    rep.join_failed = q("""SELECT props->>'code', count(*) FROM events
                           WHERE name = 'join_failed' AND occurred_at >= %(since)s AND occurred_at < %(until)s
                           GROUP BY 1 ORDER BY 2 DESC, 1""")
    rep.tabs = q("""SELECT props->>'tab', count(DISTINCT visitor_id) FROM events
                    WHERE name = 'tab_viewed' AND occurred_at >= %(since)s AND occurred_at < %(until)s GROUP BY 1 ORDER BY 2 DESC, 1""")
    rep.filters = q("""SELECT props->>'filter', count(*) FROM events
                       WHERE name = 'filter_changed' AND occurred_at >= %(since)s AND occurred_at < %(until)s GROUP BY 1 ORDER BY 2 DESC, 1""")
    rep.ratings = q("""SELECT props->>'score', props->>'status', count(*) FROM events
                       WHERE name = 'rating_submitted' AND occurred_at >= %(since)s AND occurred_at < %(until)s
                       GROUP BY 1, 2 ORDER BY 1, 2""")
    rep.minutes_to_join = conn.execute("""
        WITH f AS (
          SELECT visitor_id,
                 min(occurred_at) FILTER (WHERE name = 'app_opened')  AS opened,
                 min(occurred_at) FILTER (WHERE name = 'post_joined') AS joined
          FROM events WHERE occurred_at >= %(since)s AND occurred_at < %(until)s AND visitor_id IS NOT NULL GROUP BY visitor_id)
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM joined - opened) / 60)
        FROM f WHERE joined >= opened""", p).fetchone()[0]
    rep.no_visitor_id = conn.execute(
        "SELECT count(*) FROM events WHERE occurred_at >= %(since)s AND occurred_at < %(until)s AND visitor_id IS NULL", p).fetchone()[0]
    conn.rollback()
    return rep


def _pct(v) -> str:
    return "-" if v is None else f"{float(v):.1f}%"


def _table(head: list[str], rows: list) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return out


def render(rep: Report) -> str:
    kst = timezone(timedelta(hours=9))
    fmt = lambda d: d.astimezone(kst).strftime("%Y-%m-%d %H:%M")  # noqa: E731
    lines = [f"# 밥친구 퍼널 리포트", "",
             f"기간: {fmt(rep.since)} ~ {fmt(rep.until)} (KST)  ",
             f"앱을 연 방문자 {rep.visitors}명, 이벤트 화면 {rep.events.get('client', 0)}건 · 서버 {rep.events.get('server', 0)}건", ""]
    if rep.visitors == 0:
        return "\n".join(lines + ["이 기간에 기록된 방문이 없습니다.", ""])
    if rep.visitors < SMALL_SAMPLE:
        lines += [f"> 방문자가 {SMALL_SAMPLE}명보다 적습니다. 한두 명의 행동으로 비율이 크게 바뀌므로 비율보다 인원수를 보세요.", ""]

    lines += ["## 퍼널", ""]
    lines += _table(["단계", "이름", "방문자", "전체 대비", "이전 단계 대비"],
                    [(s, n, v, _pct(a), _pct(b)) for s, n, v, a, b in rep.funnel])
    drops = [(rep.funnel[i - 1][2] - r[2], rep.funnel[i - 1][1], r[1]) for i, r in enumerate(rep.funnel) if i]
    worst = max(drops, key=lambda d: d[0], default=None)  # 같으면 앞 단계
    if worst and worst[0] > 0:
        lines += ["", f"가장 많이 빠진 구간: **{worst[1]} → {worst[2]}** ({worst[0]}명)"]
    if rep.minutes_to_join is not None:
        lines += [f"앱을 처음 연 뒤 첫 참여까지 걸린 시간 (중앙값): {rep.minutes_to_join:.1f}분"]

    lines += ["", "## 참여 실패 이유", ""]
    lines += (_table(["이유", "건수"], [(JOIN_FAILED.get(c, c), n) for c, n in rep.join_failed])
              if rep.join_failed else ["없음"])
    lines += ["", "## 화면 사용", ""]
    lines += _table(["탭", "본 방문자"], [(TABS.get(t, t), n) for t, n in rep.tabs]) if rep.tabs else ["탭 이동 기록 없음"]
    if rep.filters:
        lines += [""] + _table(["필터", "선택 횟수"], rep.filters)
    lines += ["", "## 평가", ""]
    if rep.ratings:
        total = sum(n for *_, n in rep.ratings)
        lines += _table(["점수", "처리", "건수", "비율"],
                        [(SCORES.get(s, s), "검토 대기" if st == "pending_review" else "바로 반영", n,
                          f"{100 * n / total:.0f}%") for s, st, n in rep.ratings])
    else:
        lines += ["평가 기록 없음"]
    lines += ["", "## 데이터 품질", "",
              f"- 방문자 id 없는 이벤트: {rep.no_visitor_id}건 (헤더 없이 API를 직접 부른 요청 등)",
              "- 단계별 '도달 인원'이라 앞 단계를 건너뛴 사람도 셉니다 (db/funnel.sql 설명 참고).", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(prog="python -m analysis.report", description="이벤트 퍼널 리포트")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    with psycopg.connect(os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)) as conn:
        text = render(build(conn, args.days))
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"리포트 -> {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
