"""모집글 작성·취소, 학교, 의견, 데모 글 갱신."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

import load_seed
from api.main import create_app
from test_join import auth, guest


@pytest.fixture
def clean(conn):
    """테스트가 만든 글과 의견을 지워 다른 테스트가 보는 시드 80개를 그대로 둔다."""
    conn.rollback()
    before = {r[0] for r in conn.execute("SELECT id FROM posts")}
    conn.commit()
    yield
    conn.rollback()
    conn.execute("DELETE FROM posts WHERE NOT (id = ANY(%s))", [list(before)])
    conn.execute("DELETE FROM feedback")
    conn.commit()


def soon(hours=24):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def body(**kw):
    return {"title": "점심 같이 먹어요", "place": "학생회관 1층", "meet_at": soon(), "capacity": 3, **kw}


def create(client, g, **kw):
    return client.post("/api/posts", json=body(**kw), headers=auth(g))


def new_guest(client, nickname="가", school=None):
    return client.post("/api/guests", json={"nickname": nickname, "school": school}).json()


# --- 작성 -----------------------------------------------------------------------------

def test_created_post_is_visible_to_others_and_joinable(client, clean):
    a, b = new_guest(client, "올린이", "부경대"), new_guest(client, "참여자", "경성대")
    r = create(client, a, description="  편하게 먹어요  ")
    assert r.status_code == 201
    p = r.json()
    assert (p["joined"], p["status"], p["joined_by_me"], p["match_type"]) == (1, "open", True, "group")
    assert (p["host"]["id"], p["host"]["school"], p["description"]) == (a["user_id"], "부경대", "편하게 먹어요")
    seen = next(x for x in client.get("/api/posts", headers=auth(b)).json() if x["id"] == p["id"])
    assert seen["title"] == "점심 같이 먹어요" and not seen["joined_by_me"]
    assert client.post(f"/api/posts/{p['id']}/join", headers=auth(b)).json()["joined"] == 2


def test_create_needs_guest(client, clean):
    assert client.post("/api/posts", json=body()).status_code == 401


def test_two_person_post_is_one_to_one_and_full_after_one_join(client, clean):
    a, b = guest(client, "가"), guest(client, "나")
    p = create(client, a, capacity=2).json()
    assert p["match_type"] == "one_to_one"
    assert client.post(f"/api/posts/{p['id']}/join", headers=auth(b)).json()["status"] == "full"


@pytest.mark.parametrize("change", [
    {"title": " "}, {"title": "가" * 61}, {"place": "  "}, {"capacity": 1}, {"capacity": 5},
    {"meet_at": "2020-01-01T12:00:00+09:00"}, {"meet_at": soon(24 * 15)},
    {"meet_at": "2099-01-01T12:00:00"},           # 시간대가 없는 시각
    {"description": "가" * 241},
])
def test_invalid_post(client, clean, change):
    assert create(client, guest(client), **change).status_code == 422


def test_open_post_limit_and_cancel_frees_a_slot(client, clean):
    g = guest(client)
    ids = [create(client, g).json()["id"] for _ in range(3)]
    r = create(client, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "too_many_open"
    assert client.delete(f"/api/posts/{ids[0]}", headers=auth(g)).status_code == 204
    assert create(client, g).status_code == 201


def test_open_post_limit_holds_under_concurrent_requests(live_server, client, clean, conn):
    g = guest(client)

    def send(_):
        return httpx.post(f"{live_server}/api/posts", json=body(), headers=auth(g), timeout=20).status_code

    with ThreadPoolExecutor(10) as ex:
        codes = list(ex.map(send, range(10)))
    assert sorted(codes) == [201] * 3 + [409] * 7
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM posts WHERE host_id = %s", [g["user_id"]]).fetchone()[0] == 3


# --- 취소 -----------------------------------------------------------------------------

def test_cancel_hides_post_and_returns_deposits(client, clean, conn):
    a, b = guest(client, "가"), guest(client, "나")
    pid = create(client, a).json()["id"]
    client.post(f"/api/posts/{pid}/join", headers=auth(b))
    client.post(f"/api/posts/{pid}/deposit", headers=auth(b))
    assert client.delete(f"/api/posts/{pid}", headers=auth(a)).status_code == 204
    assert client.delete(f"/api/posts/{pid}", headers=auth(a)).status_code == 204  # 다시 보내도 같다
    assert pid not in [p["id"] for p in client.get("/api/posts", headers=auth(b)).json()]
    assert client.get("/api/me/meals", headers=auth(b)).json() == []
    assert client.post(f"/api/posts/{pid}/join", headers=auth(guest(client))).status_code == 409
    assert client.post(f"/api/posts/{pid}/deposit", headers=auth(b)).status_code == 409
    conn.rollback()
    assert conn.execute("SELECT status FROM deposits WHERE post_id = %s", [pid]).fetchall() == [("returned",)]
    assert [n for n, in conn.execute("SELECT name FROM events WHERE post_id = %s ORDER BY id", [pid])] == [
        "post_created", "post_joined", "deposit_held", "post_cancelled"]


def test_only_host_can_cancel(client, clean):
    a, b = guest(client, "가"), guest(client, "나")
    pid = create(client, a).json()["id"]
    client.post(f"/api/posts/{pid}/join", headers=auth(b))
    assert client.delete(f"/api/posts/{pid}", headers=auth(b)).status_code == 403
    assert client.delete(f"/api/posts/{pid}").status_code == 401
    assert client.delete("/api/posts/99999999", headers=auth(a)).status_code == 404
    assert client.get(f"/api/posts/{pid}").json()["status"] == "open"


def test_confirmed_or_past_post_cannot_be_cancelled(client, clean, make_post):
    a, b = guest(client, "가"), guest(client, "나")
    pid = create(client, a).json()["id"]
    client.post(f"/api/posts/{pid}/join", headers=auth(b))
    for g in (a, b):
        client.post(f"/api/posts/{pid}/deposit", headers=auth(g))
    assert client.post(f"/api/posts/{pid}/confirm", headers=auth(a)).status_code == 200
    r = client.delete(f"/api/posts/{pid}", headers=auth(a))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "closed"
    past = make_post(capacity=3, host=a["user_id"], hours_from_now=-1)
    assert client.delete(f"/api/posts/{past}", headers=auth(a)).json()["detail"]["code"] == "past"


# --- 학교와 프로필 -----------------------------------------------------------------------

def test_school_is_optional_and_limited(client):
    assert new_guest(client, school=None)["user_id"]
    assert client.post("/api/guests", json={"nickname": "가", "school": "서울대"}).status_code == 422
    assert client.post("/api/guests", json={"nickname": "   "}).status_code == 422


def test_profile_update_shows_on_existing_post(client, clean):
    g = new_guest(client, "처음", "경성대")
    pid = create(client, g).json()["id"]
    r = client.put("/api/me", json={"nickname": "바꿈", "school": "부경대"}, headers=auth(g))
    assert r.status_code == 200 and r.json()["school"] == "부경대"
    host = client.get(f"/api/posts/{pid}").json()["host"]
    assert (host["nickname"], host["school"]) == ("바꿈", "부경대")
    assert client.put("/api/me", json={"nickname": "x"}).status_code == 401


def test_demo_hosts_use_both_schools(client):
    schools = [p["host"]["school"] for p in client.get("/api/posts").json() if p["host"]["school"]]
    assert set(schools) == {"경성대", "부경대"}


# --- 의견 -------------------------------------------------------------------------------

def test_feedback_is_saved_and_limited(client, clean, conn):
    g = guest(client)
    f = {"ease": 4, "intent": "maybe", "good": " 좋아요 ", "bad": ""}
    for _ in range(3):
        assert client.post("/api/feedback", json=f, headers=auth(g)).status_code == 201
    assert client.post("/api/feedback", json=f, headers=auth(g)).status_code == 429
    assert client.post("/api/feedback", json=f).status_code == 401
    assert client.post("/api/feedback", json={**f, "ease": 6}, headers=auth(g)).status_code == 422
    conn.rollback()
    assert conn.execute("SELECT DISTINCT ease, intent, good, bad FROM feedback").fetchall() == [(4, "maybe", "좋아요", None)]


# --- 데모 글 갱신 (시험용 DB를 망가뜨리지 않게 트랜잭션 안에서 하고 되돌린다) ------------------------

@pytest.fixture
def tx(conn):
    conn.rollback()
    yield conn
    conn.rollback()


def test_titles_have_no_relative_day():
    titles = [load_seed.demo_title(p["title"]) for p in load_seed.read_csv("posts.csv")]
    assert not [t for t in titles if t.startswith(("오늘", "내일"))] and all(titles)


def test_refresh_moves_demo_posts_once_a_day(tx):
    day = datetime.now(load_seed.KST).date() + timedelta(days=30)
    assert load_seed.refresh_demo(tx, day) is True
    n, first = tx.execute("""SELECT count(*), min(meet_at AT TIME ZONE 'Asia/Seoul')::date FROM posts p
                             JOIN users u ON u.id = p.host_id WHERE u.is_demo""").fetchone()
    assert (n, first) == (80, day)
    assert load_seed.refresh_demo(tx, day) is False              # 같은 날에는 다시 하지 않는다
    assert load_seed.refresh_demo(tx, day + timedelta(days=1)) is True
    assert tx.execute("SELECT count(*) FROM users WHERE is_demo").fetchone()[0] == 88  # 쌓이지 않는다 (호스트 80 + 참여자 8)


def test_refresh_keeps_real_users_posts_meals_and_prices(tx):
    q = lambda s, *a: tx.execute(s, a).fetchone()  # noqa: E731
    u = q("INSERT INTO users (nickname) VALUES ('실사용자') RETURNING id")[0]
    mine = q("INSERT INTO posts (host_id, title, meet_at, capacity, match_type) "
             "VALUES (%s, '내 글', now() + interval '1 day', 3, 'group') RETURNING id", u)[0]
    joined, host = q("SELECT p.id, p.host_id FROM posts p JOIN users h ON h.id = p.host_id "
                     "WHERE h.is_demo AND p.status = 'open' LIMIT 1")
    tx.execute("INSERT INTO participants (post_id, user_id) VALUES (%s, %s)", [joined, u])
    other = q("SELECT h.id FROM posts p JOIN users h ON h.id = p.host_id WHERE h.is_demo AND p.id <> %s LIMIT 1", joined)[0]
    tx.execute("INSERT INTO blocks (user_id, blocked_id) VALUES (%s, %s)", [u, other])
    tx.execute("UPDATE restaurants SET price_krw = 12345 WHERE source_key = 'real-1'")
    load_seed.refresh_demo(tx, datetime.now(load_seed.KST).date() + timedelta(days=30))
    assert q("SELECT count(*) FROM posts WHERE id IN (%s, %s)", mine, joined)[0] == 2
    assert q("SELECT count(*) FROM users WHERE id IN (%s, %s, %s)", u, host, other)[0] == 3
    assert q("SELECT count(*) FROM blocks WHERE user_id = %s", u)[0] == 1
    assert q("SELECT price_krw FROM restaurants WHERE source_key = 'real-1'")[0] == 12345


def test_refresh_runs_only_when_enabled(db_url, monkeypatch):
    calls = []
    monkeypatch.setattr("api.main.refresh_demo", lambda conn, day: calls.append(day))
    with TestClient(create_app(db_url)) as c:
        c.get("/api/posts")
    assert calls == []
    with TestClient(create_app(db_url, demo_refresh=True)) as c:
        c.get("/api/posts")
        c.get("/api/posts")
    assert len(calls) == 1   # 같은 날 두 번째 요청은 DB를 보지 않는다


def test_concurrent_refresh_inserts_once(db_url):
    """별도 DB에서 동시에 8번 갱신해도 데모 글은 80개다."""
    import simulate_usage
    info = psycopg.conninfo.conninfo_to_dict(db_url)
    url = psycopg.conninfo.make_conninfo(**{**info, "dbname": "bapchingu_refresh_sim"})
    simulate_usage.reset(url)
    day = datetime.now(load_seed.KST).date()

    def run(_):
        with psycopg.connect(url) as c:
            return load_seed.refresh_demo(c, day)
    try:
        with ThreadPoolExecutor(8) as ex:
            assert sorted(ex.map(run, range(8))) == [False] * 7 + [True]
        with psycopg.connect(url) as c:
            assert c.execute("SELECT count(*) FROM posts").fetchone()[0] == 80
    finally:
        info.pop("dbname")
        with psycopg.connect(psycopg.conninfo.make_conninfo(**info, dbname="postgres"), autocommit=True) as c:
            c.execute("DROP DATABASE IF EXISTS bapchingu_refresh_sim WITH (FORCE)")
