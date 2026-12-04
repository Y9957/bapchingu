"""읽기 API 테스트. 실제 PostgreSQL에 시드를 적재한 상태에서 HTTP로 호출한다."""
import csv
from datetime import datetime, timedelta

import pytest

from conftest import BASE_DATE, KST, ROOT
from load_seed import demo_title

SEED_POSTS = list(csv.DictReader(open(ROOT / "seed" / "posts.csv", encoding="utf-8")))
SEED_RESTAURANTS = list(csv.DictReader(open(ROOT / "seed" / "restaurants.csv", encoding="utf-8")))


# --- health ----------------------------------------------------------------

def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": "ok"}


# --- /api/posts ------------------------------------------------------------

def test_posts_returns_all_seed_posts(client):
    posts = client.get("/api/posts").json()
    assert len(posts) == len(SEED_POSTS) == 80


def test_posts_sorted_by_meet_at(client):
    posts = client.get("/api/posts").json()
    times = [datetime.fromisoformat(p["meet_at"]) for p in posts]
    assert times == sorted(times)


def test_post_shape_and_no_private_fields(client):
    p = client.get("/api/posts", params={"limit": 1}).json()[0]
    assert set(p) == {"id", "title", "description", "place", "restaurant", "meet_at", "capacity",
                      "joined", "match_type", "status", "topics", "host", "joined_by_me"}
    assert p["joined_by_me"] is False  # 토큰 없이 조회하면 항상 false
    assert set(p["host"]) == {"id", "nickname", "school", "verified", "emoji", "department", "grade", "bapkg"}
    assert "email" not in p["host"]


def test_meet_at_is_kst_and_matches_seed(client):
    """'오늘'/'내일'/'목요일' 같은 상대 날짜가 기준일에 맞는 KST 절대 시각으로 바뀌었는지."""
    posts = client.get("/api/posts").json()
    by_title = {}
    for p in posts:
        by_title.setdefault((p["title"], p["host"]["nickname"]), p)

    seed = SEED_POSTS[0]  # 1번 글: 지민, '오늘' 12:30
    assert (seed["who"], seed["date"], seed["time"]) == ("지민", "오늘", "12:30")
    api = by_title[(demo_title(seed["title"]), seed["who"])]
    meet_at = datetime.fromisoformat(api["meet_at"])
    assert meet_at.utcoffset() == timedelta(hours=9)
    assert meet_at.date() == BASE_DATE
    assert (meet_at.hour, meet_at.minute) == (12, 30)


def test_joined_never_exceeds_capacity_and_status_consistent(client):
    for p in client.get("/api/posts").json():
        assert 1 <= p["joined"] <= p["capacity"], p["id"]
        assert p["status"] == ("full" if p["joined"] >= p["capacity"] else "open"), p["id"]
        assert p["match_type"] == ("one_to_one" if p["capacity"] == 2 else "group")


def test_joined_counts_match_seed(client):
    api = sorted((p["title"], p["host"]["nickname"], p["joined"], p["capacity"])
                 for p in client.get("/api/posts").json())
    seed = sorted((demo_title(s["title"]), s["who"], int(s["joined"]), int(s["max"])) for s in SEED_POSTS)
    assert api == seed


def test_status_filter(client):
    full = client.get("/api/posts", params={"status": "full"}).json()
    assert full and all(p["status"] == "full" for p in full)
    assert client.get("/api/posts", params={"status": "cancelled"}).json() == []


def test_invalid_status_is_422(client):
    assert client.get("/api/posts", params={"status": "deleted"}).status_code == 422


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"offset": -1}])
def test_invalid_paging_is_422(client, params):
    assert client.get("/api/posts", params=params).status_code == 422


def test_paging(client):
    all_ids = [p["id"] for p in client.get("/api/posts").json()]
    page1 = [p["id"] for p in client.get("/api/posts", params={"limit": 10}).json()]
    page2 = [p["id"] for p in client.get("/api/posts", params={"limit": 10, "offset": 10}).json()]
    assert page1 + page2 == all_ids[:20]


def test_upcoming_hides_past_posts(client, conn):
    """지난 약속은 기본 목록에서 빠지고, upcoming=false면 보인다."""
    pid = client.get("/api/posts", params={"limit": 1}).json()[0]["id"]
    original = conn.execute("SELECT meet_at FROM posts WHERE id = %s", [pid]).fetchone()[0]
    conn.execute("UPDATE posts SET meet_at = now() - interval '1 hour' WHERE id = %s", [pid])
    conn.commit()
    try:
        assert pid not in [p["id"] for p in client.get("/api/posts").json()]
        assert pid in [p["id"] for p in client.get("/api/posts", params={"upcoming": "false"}).json()]
    finally:
        conn.execute("UPDATE posts SET meet_at = %s WHERE id = %s", [original, pid])
        conn.commit()


def test_get_post_by_id(client):
    first = client.get("/api/posts", params={"limit": 1}).json()[0]
    r = client.get(f"/api/posts/{first['id']}")
    assert r.status_code == 200
    assert r.json() == first


def test_get_missing_post_is_404(client):
    assert client.get("/api/posts/999999").status_code == 404


def test_place_uses_restaurant_name_when_linked(client, conn):
    pid = client.get("/api/posts", params={"limit": 1}).json()[0]["id"]
    rid, name = conn.execute("SELECT id, name FROM restaurants ORDER BY id LIMIT 1").fetchone()
    conn.execute("UPDATE posts SET restaurant_id = %s WHERE id = %s", [rid, pid])
    conn.commit()
    try:
        p = client.get(f"/api/posts/{pid}").json()
        assert p["place"] == name
        assert p["restaurant"] == {"id": rid, "name": name}
    finally:
        conn.execute("UPDATE posts SET restaurant_id = NULL WHERE id = %s", [pid])
        conn.commit()


# --- /api/restaurants ------------------------------------------------------

def test_restaurants_returns_all_seed(client):
    rows = client.get("/api/restaurants").json()
    assert len(rows) == len(SEED_RESTAURANTS) == 43
    assert {r["source_key"] for r in rows} == {s["id"] for s in SEED_RESTAURANTS}


def test_unknown_price_is_null_not_zero(client):
    rows = client.get("/api/restaurants").json()
    unknown = [r for r in rows if r["price_krw"] is None]
    assert len(unknown) == 4
    assert all(not r["price_verified"] and not r["price_per_person"] for r in unknown)


def test_area_and_category_filters(client):
    rows = client.get("/api/restaurants", params={"area": "경성대 주변"}).json()
    assert len(rows) == 20 and all(r["area"] == "경성대 주변" for r in rows)
    rows = client.get("/api/restaurants", params={"category": "한식"}).json()
    assert rows and all(r["category"] == "한식" for r in rows)


def test_max_price_excludes_per_100g_and_set_prices(client):
    """'삼겹살 100g 10,000원'은 1인 한 끼 가격이 아니므로 1만원 예산 결과에 들어오면 안 된다."""
    rows = client.get("/api/restaurants", params={"max_price": 10000}).json()
    keys = {r["source_key"] for r in rows}
    expected = {s["id"] for s in SEED_RESTAURANTS
                if s["price"] and int(s["price"]) <= 10000 and s["budgetEligible"] == "True"}
    assert keys == expected
    assert "real-41" not in keys  # 육즙가득 삼겹살 100g, 10000원
    assert all(r["price_krw"] <= 10000 and r["price_per_person"] for r in rows)


def test_invalid_max_price_is_422(client):
    assert client.get("/api/restaurants", params={"max_price": 0}).status_code == 422


def test_votes_counted_from_votes_table(client, conn):
    rid = conn.execute("SELECT id FROM restaurants ORDER BY id LIMIT 1").fetchone()[0]
    uid = conn.execute("SELECT id FROM users LIMIT 1").fetchone()[0]
    conn.execute("INSERT INTO restaurant_votes (restaurant_id, user_id) VALUES (%s, %s)", [rid, uid])
    conn.commit()
    try:
        row = next(r for r in client.get("/api/restaurants").json() if r["id"] == rid)
        assert row["votes"] == 1
    finally:
        conn.execute("DELETE FROM restaurant_votes WHERE restaurant_id = %s", [rid])
        conn.commit()


# --- 프론트엔드 제공 ----------------------------------------------------------

def test_frontend_is_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert 'src="adapter.js"' in r.text
    assert client.get("/adapter.js").status_code == 200


def test_frontend_has_no_hardcoded_endpoint_or_demo_data(client):
    html = client.get("/").text
    assert "script.google.com/macros/s/AK" not in html
    assert "extendedDemoPosts" not in html and "demoRestaurants" not in html


# --- DB가 꺼져 있을 때 ---------------------------------------------------------

def test_db_down_returns_503():
    from fastapi.testclient import TestClient
    from api.main import create_app

    bad = create_app("postgresql://bap:bap@localhost:1/none?connect_timeout=1")
    with TestClient(bad) as c:
        assert c.get("/api/health").status_code == 503
