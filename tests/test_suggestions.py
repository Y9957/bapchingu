"""사용자 맛집 추천: 추천 -> 검토 대기 -> 검토 CSV에서 approve/reject -> 앱 반영."""
import psycopg
import pytest

from pipeline import review
from test_join import auth, guest


@pytest.fixture
def clean(db_url):
    def wipe():
        with psycopg.connect(db_url) as c:
            c.execute("DELETE FROM restaurants WHERE source_key LIKE 'user:%'")
    wipe()
    yield
    wipe()


def body(name="새로운 국밥집", **kw):
    return {"name": name, "area": "경성대 주변", "category": "한식", "menu": "돼지국밥",
            "price_krw": 9000, "price_per_person": True, "reason": "국물이 진해요", **kw}


def suggest(client, g, **kw):
    return client.post("/api/restaurants/suggestions", json=body(**kw), headers=auth(g))


def test_needs_guest(client, clean):
    assert client.post("/api/restaurants/suggestions", json=body()).status_code == 401


def test_suggestion_waits_for_review(client, conn, clean):
    g = guest(client)
    r = suggest(client, g)
    assert r.status_code == 201
    s = r.json()
    assert s["status"] == "pending" and s["menu"] == "돼지국밥" and s["price_krw"] == 9000

    # 앱 목록에는 아직 없다
    assert "새로운 국밥집" not in [x["name"] for x in client.get("/api/restaurants").json()]
    # 추천한 가격은 reported_* 칸에만. '확인된 가격'(price_krw)은 비어 있다
    conn.rollback()
    row = conn.execute("""SELECT status, price_krw, price_verified, reported_price_krw, reported_per_person,
                                 suggested_by::text FROM restaurants WHERE id = %s""", [s["id"]]).fetchone()
    assert row == ("suggested", None, False, 9000, True, g["user_id"])
    assert client.get("/api/me/suggestions", headers=auth(g)).json()[0]["id"] == s["id"]
    ev = conn.execute("SELECT props FROM events WHERE name = 'restaurant_suggested' AND user_id = %s",
                      [g["user_id"]]).fetchone()
    assert ev[0] == {"category": "한식", "has_price": True}


def test_my_suggestions_are_only_mine(client, clean):
    a, b = guest(client, "가"), guest(client, "나")
    suggest(client, a)
    assert client.get("/api/me/suggestions", headers=auth(b)).json() == []


@pytest.mark.parametrize("name,msg", [
    ("거창맷돌 순두부", "이미 맛집 목록에 있는"),   # 시드 '거창맷돌순두부'와 공백만 다름
    ("새로운 국밥집", "확인을 기다리는"),
])
def test_duplicate_names_are_refused(client, clean, name, msg):
    g = guest(client)
    suggest(client, g)
    r = suggest(client, guest(client, "다른사람"), name=name)
    assert r.status_code == 409 and msg in r.json()["detail"]["message"]


@pytest.mark.parametrize("change,code", [
    ({"price_krw": None, "price_per_person": True}, "price_required"),
    ({"area": "해운대"}, None),
    ({"category": "카페"}, None),
    ({"price_krw": 0}, None),
    ({"reason": ""}, None),
])
def test_invalid_input(client, clean, change, code):
    r = suggest(client, guest(client), **change)
    assert r.status_code == 422
    if code:
        assert r.json()["detail"]["code"] == code


def test_daily_limit(client, clean):
    g = guest(client)
    for i in range(5):
        assert suggest(client, g, name=f"추천식당{i}").status_code == 201
    r = suggest(client, g, name="추천식당5")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "too_many"


def test_review_shows_reported_values_but_keeps_price_unverified(client, conn, clean):
    g = guest(client)
    sid = suggest(client, g).json()["id"]
    conn.rollback()
    row = next(r for r in review.export_rows(conn) if r["id"] == sid)
    assert review.export_rows(conn)[0]["source"] == "사용자 추천"  # 사용자 추천이 맨 위
    assert (row["source"], row["reported_menu"], row["reported_price_krw"], row["reported_per_person"],
            row["reason"]) == ("사용자 추천", "돼지국밥", 9000, "Y", "국물이 진해요")
    assert row["menu"] == "" and row["price_krw"] == ""  # 검토자가 확인하고 직접 적어야 한다

    # 검토자가 그냥 approve만 하면 앱에 보이지만 가격은 '확인 안 됨'
    review.apply_rows(conn, [{**row, "action": "approve"}])
    conn.commit()
    hit = next(x for x in client.get("/api/restaurants").json() if x["id"] == sid)
    assert hit["price_krw"] is None and not hit["price_verified"]
    assert client.get("/api/me/suggestions", headers=auth(g)).json()[0]["status"] == "approved"


def test_reviewer_confirmed_price_goes_into_budget_filter(client, conn, clean):
    g = guest(client)
    sid = suggest(client, g).json()["id"]
    conn.rollback()
    row = next(r for r in review.export_rows(conn) if r["id"] == sid)
    review.apply_rows(conn, [{**row, "action": "approve", "menu": "돼지국밥", "price_krw": "9000",
                              "price_per_person": "Y"}])
    conn.commit()
    cheap = client.get("/api/restaurants", params={"max_price": 9000}).json()
    assert sid in [x["id"] for x in cheap]


def test_rejected_suggestion(client, conn, clean):
    g = guest(client)
    sid = suggest(client, g).json()["id"]
    conn.rollback()
    review.apply_rows(conn, [{"id": str(sid), "action": "reject"}])
    conn.commit()
    assert client.get("/api/me/suggestions", headers=auth(g)).json()[0]["status"] == "rejected"
    r = suggest(client, guest(client, "또"))  # 제외된 이름은 다시 받지 않는다
    assert r.status_code == 409 and "제외된" in r.json()["detail"]["message"]
