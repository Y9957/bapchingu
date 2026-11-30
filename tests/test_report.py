"""6단계: 퍼널 리포트와 시뮬레이터."""
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

import simulate_usage
from analysis import report
from conftest import ROOT, TEST_URL

# 기준 시각. db/funnel.sql은 DB의 now()를 쓰므로 실제 현재 시각에 맞춘다
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def insert(conn, rows):
    """rows: (몇 분 전, source, name, visitor, post_id, props)"""
    import json
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO events (occurred_at, source, name, visitor_id, post_id, props)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            [(NOW - timedelta(minutes=m), s, n, v, p, json.dumps(props or {}, ensure_ascii=False))
             for m, s, n, v, p, props in rows])


@pytest.fixture
def scenario(conn):
    """방문자 4명. A는 앱을 연 지 5분 뒤 참여, B는 10분 뒤 참여, C는 상세만 보고 정원 마감으로 실패.
    E는 앱을 열기 전에 참여해 있었다 (걸린 시간 계산에서 뺀다).
    40일 전 방문자 D와 기준 시각 뒤의 방문자는 기간 밖이라 세지 않는다. 트랜잭션은 테스트 뒤 되돌린다."""
    conn.rollback()
    conn.execute("DELETE FROM events")
    post = conn.execute("SELECT id FROM posts LIMIT 1").fetchone()[0]
    A, B, C, D, E = (str(uuid.uuid4()) for _ in range(5))
    insert(conn, [
        (60, "client", "app_opened", A, None, None), (60, "client", "tab_viewed", A, None, {"tab": "find"}),
        (58, "client", "post_viewed", A, post, {"from": "find"}), (55, "server", "post_joined", A, post, None),
        (50, "client", "app_opened", B, None, None), (49, "client", "filter_changed", B, None, {"filter": "점심"}),
        (45, "client", "post_viewed", B, post, None), (40, "server", "post_joined", B, post, None),
        (40, "server", "deposit_held", B, post, None),
        (30, "client", "app_opened", C, None, None), (29, "client", "tab_viewed", C, None, {"tab": "restaurants"}),
        (28, "client", "post_viewed", C, post, None), (27, "client", "join_failed", C, post, {"code": "full"}),
        (20, "server", "rating_submitted", A, post, {"score": "good", "status": "applied"}),
        (20, "server", "rating_submitted", B, post, {"score": "bad", "status": "pending_review"}),
        (10, "server", "guest_created", None, None, None),
        (60 * 24 * 40, "client", "app_opened", D, None, None),
        (70, "server", "post_joined", E, post, None), (15, "client", "app_opened", E, None, None),
        (-5, "client", "app_opened", str(uuid.uuid4()), None, None),  # 기준 시각 이후: 세지 않는다
    ])
    yield
    conn.rollback()


def test_report_counts(scenario, conn):
    rep = report.build(conn, days=30, now=NOW)
    assert rep.visitors == 4
    assert [(r[1], r[2]) for r in rep.funnel][:4] == [("앱 열기", 4), ("모집글 상세 보기", 3), ("참여", 3), ("예약금 예치", 1)]
    assert rep.join_failed == [("full", 1)]
    assert rep.tabs == [("find", 1), ("restaurants", 1)]
    assert rep.filters == [("점심", 1)]
    assert rep.ratings == [("bad", "pending_review", 1), ("good", "applied", 1)]
    assert rep.minutes_to_join == pytest.approx(7.5)  # 5분, 10분의 중앙값
    assert rep.no_visitor_id == 1
    assert rep.events == {"client": 11, "server": 7}


def test_report_matches_funnel_sql(scenario, conn):
    """리포트의 퍼널은 db/funnel.sql과 같은 정의를 쓴다 (기간만 바꿔 끼움)."""
    conn.execute("DELETE FROM events WHERE occurred_at > now()")  # funnel.sql은 끝 시각 조건이 없다
    direct = conn.execute((ROOT / "db" / "funnel.sql").read_text(encoding="utf-8")).fetchall()
    rep = report.build(conn, days=30, now=conn.execute("SELECT now()").fetchone()[0])
    assert [tuple(r) for r in direct] == rep.funnel


def test_render_markdown(scenario, conn):
    text = report.render(report.build(conn, days=30, now=NOW))
    assert "방문자가 30명보다 적습니다" in text
    assert "가장 많이 빠진 구간: **참여 → 예약금 예치** (2명)" in text
    assert "| 정원 마감 | 1 |" in text and "| 밥친구 찾기 | 1 |" in text
    assert "| 아쉬워요 | 검토 대기 | 1 | 50% |" in text


def test_render_empty_period(conn):
    conn.rollback()
    text = report.render(report.build(conn, days=1, now=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    assert "기록된 방문이 없습니다" in text


# --- 시뮬레이터 -----------------------------------------------------------------------

@pytest.mark.parametrize("dbname", ["bapchingu", "bapchingu_test", "sim_bapchingu"])
def test_simulator_refuses_non_sim_database(dbname):
    with pytest.raises(SystemExit, match="_sim"):
        simulate_usage.check_sim_url(f"postgresql://bap:bap@localhost:5432/{dbname}")


def test_simulation_feeds_report_consistently():
    """시뮬레이터가 실제 API로 남긴 기록을 리포트가 같은 숫자로 센다."""
    info = psycopg.conninfo.conninfo_to_dict(TEST_URL)
    url = psycopg.conninfo.make_conninfo(**{**info, "dbname": "bapchingu_pytest_sim"})
    simulate_usage.reset(url)
    try:
        stats = simulate_usage.simulate(url, visitors=25, seed=1)
        with psycopg.connect(url) as c:
            rep = report.build(c, days=1)
        steps = {r[1]: r[2] for r in rep.funnel}
        assert steps["앱 열기"] == 25
        assert steps["참여"] == stats["joined"] and steps["예약금 예치"] == stats["deposited"]
        assert sum(n for _, n in rep.join_failed) == stats["join_failed"]
        assert sum(n for *_, n in rep.ratings) == stats["ratings"]
        assert stats["joined"] > 0 and stats["join_failed"] > 0  # 두 경로가 모두 실행됐는지
    finally:
        info.pop("dbname")
        with psycopg.connect(psycopg.conninfo.make_conninfo(**info, dbname="postgres"), autocommit=True) as c:
            c.execute("DROP DATABASE IF EXISTS bapchingu_pytest_sim WITH (FORCE)")
