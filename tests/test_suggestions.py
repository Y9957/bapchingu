"""사용자 제보: 맛집 추천(+1 모으기)과 가격 제보. 제보 -> 검토 대기 -> 검토 CSV -> 앱 반영."""
import psycopg
import pytest

from pipeline import review
from test_join import auth, guest

SEED = "거창맷돌순두부"  # 시드 맛집 (10,000원, 사람이 확인한 1인 가격)


@pytest.fixture
def clean(db_url):
    def wipe():
        with psycopg.connect(db_url) as c:
            c.execute("DELETE FROM restaurant_reports")
            c.execute("DELETE FROM restaurants WHERE source_key LIKE 'user:%'")
            c.execute("UPDATE restaurants SET menu = '맷돌순두부', price_krw = 10000, price_verified = true, "
                      "price_per_person = true WHERE name = %s", [SEED])
    wipe()
    yield
    wipe()


def body(name="새로운 국밥집", **kw):
    return {"name": name, "area": "경성대 주변", "category": "한식", "menu": "돼지국밥",
            "price_krw": 9000, "price_per_person": True, "reason": "국물이 진해요", **kw}


def suggest(client, g, **kw):
    return client.post("/api/restaurants/suggestions", json=body(**kw), headers=auth(g))


def mine(client, g, path="/api/me/suggestions"):
    return client.get(path, headers=auth(g)).json()


# --- 맛집 추천 -------------------------------------------------------------------------

def test_needs_guest(client, clean):
    assert client.post("/api/restaurants/suggestions", json=body()).status_code == 401


def test_suggestion_waits_for_review(client, conn, clean):
    g = guest(client)
    r = suggest(client, g)
    assert r.status_code == 201
    s = r.json()
    assert (s["status"], s["supporters"], s["first"], s["menu"], s["price_krw"]) == ("pending", 1, True, "돼지국밥", 9000)

    # 앱 목록에는 아직 없고, 추천한 가격은 제보 기록에만 있다 ('확인된 가격'은 비어 있음)
    assert "새로운 국밥집" not in [x["name"] for x in client.get("/api/restaurants").json()]
    conn.rollback()
    assert conn.execute("SELECT status, price_krw, price_verified FROM restaurants WHERE id = %s",
                        [s["id"]]).fetchone() == ("suggested", None, False)
    assert conn.execute("SELECT kind, price_krw, per_person, user_id::text FROM restaurant_reports WHERE restaurant_id = %s",
                        [s["id"]]).fetchone() == ("suggest", 9000, True, g["user_id"])
    ev = conn.execute("SELECT props FROM events WHERE name = 'restaurant_suggested' AND user_id = %s",
                      [g["user_id"]]).fetchone()
    assert ev[0] == {"category": "한식", "has_price": True, "joined": False}


def test_second_person_adds_support_instead_of_error(client, conn, clean):
    a, b = guest(client, "가"), guest(client, "나")
    first = suggest(client, a).json()
    r = suggest(client, b, name="새로운국밥집", menu="순대국", price_krw=8000, reason="양이 많아요")  # 띄어쓰기만 다름
    assert r.status_code == 200
    s = r.json()
    assert (s["id"], s["supporters"], s["first"], s["menu"]) == (first["id"], 2, False, "순대국")
    assert mine(client, a)[0]["supporters"] == 2  # 처음 추천한 사람에게도 2명으로 보인다
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM restaurants WHERE source_key LIKE 'user:%'").fetchone()[0] == 1


def test_same_person_cannot_support_twice(client, clean):
    g = guest(client)
    suggest(client, g)
    r = suggest(client, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_suggested"


def test_user_can_support_collected_candidate(client, conn, clean):
    """카카오 수집으로 들어온 검토 대기 후보를 사용자가 추천하면 새 식당을 만들지 않고 추천 수가 된다."""
    conn.rollback()
    conn.execute("""INSERT INTO restaurants (source_key, name, area, category, status)
                    VALUES ('user:test-collected', '수집된 식당', '경성대·부경대역', '분식', 'suggested')""")
    conn.commit()
    r = suggest(client, guest(client), name="수집된 식당")
    assert r.status_code == 200 and r.json()["supporters"] == 1 and r.json()["area"] == "경성대·부경대역"


@pytest.mark.parametrize("name,msg", [
    ("거창맷돌 순두부", "가격이 다르면 맛집 카드에서 제보"),   # 이미 목록에 있는 맛집
])
def test_existing_restaurant_points_to_price_report(client, clean, name, msg):
    r = suggest(client, guest(client), name=name)
    assert r.status_code == 409 and msg in r.json()["detail"]["message"]


def test_my_suggestions_are_only_mine(client, clean):
    a, b = guest(client, "가"), guest(client, "나")
    suggest(client, a)
    assert mine(client, b) == []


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


def test_daily_limit_counts_supports_too(client, clean):
    g, other = guest(client), guest(client, "남")
    suggest(client, other, name="남이추천한식당")
    for i in range(4):
        assert suggest(client, g, name=f"추천식당{i}").status_code == 201
    assert suggest(client, g, name="남이추천한식당").status_code == 200   # 다섯 번째: +1
    r = suggest(client, g, name="추천식당5")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "too_many"


def test_review_lists_most_supported_first_and_keeps_price_unverified(client, conn, clean):
    a, b = guest(client, "가"), guest(client, "나")
    one = suggest(client, a, name="한명추천").json()["id"]
    two = suggest(client, a, name="두명추천").json()["id"]
    suggest(client, b, name="두명추천", menu="순대국", price_krw=8000, price_per_person=False, reason="양 많음")
    conn.rollback()
    rows = review.export_rows(conn)
    assert [r["id"] for r in rows[:2]] == [two, one]
    top = rows[0]
    assert (top["source"], top["supporters"]) == ("사용자 추천", 2)
    assert top["reports"] == "돼지국밥 9,000원(1인) - 국물이 진해요 | 순대국 8,000원(1인 아님) - 양 많음"
    assert top["menu"] == "" and top["price_krw"] == ""  # 검토자가 확인하고 직접 적어야 한다

    # 그냥 approve만 하면 앱에 보이지만 가격은 '확인 안 됨'. 추천 기록은 accepted가 된다
    review.apply_rows(conn, [{**top, "action": "approve"}])
    conn.commit()
    hit = next(x for x in client.get("/api/restaurants").json() if x["id"] == two)
    assert hit["price_krw"] is None and not hit["price_verified"]
    assert mine(client, b)[0]["status"] == "approved"
    assert {s for (s,) in conn.execute("SELECT status FROM restaurant_reports WHERE restaurant_id = %s", [two])} == {"accepted"}


def test_reviewer_confirmed_price_goes_into_budget_filter(client, conn, clean):
    sid = suggest(client, guest(client)).json()["id"]
    conn.rollback()
    row = next(r for r in review.export_rows(conn) if r["id"] == sid)
    review.apply_rows(conn, [{**row, "action": "approve", "menu": "돼지국밥", "price_krw": "9000",
                              "price_per_person": "Y"}])
    conn.commit()
    assert sid in [x["id"] for x in client.get("/api/restaurants", params={"max_price": 9000}).json()]


def test_rejected_suggestion(client, conn, clean):
    g = guest(client)
    sid = suggest(client, g).json()["id"]
    conn.rollback()
    review.apply_rows(conn, [{"id": str(sid), "action": "reject"}])
    conn.commit()
    assert mine(client, g)[0]["status"] == "rejected"
    r = suggest(client, guest(client, "또"))  # 제외된 이름은 다시 받지 않는다
    assert r.status_code == 409 and "제외된" in r.json()["detail"]["message"]


def test_merge_keeps_reports_and_existing_data(client, conn, clean):
    """사용자 추천이 기존 맛집과 같은 곳이면 merge. 추천 기록은 그 맛집으로 옮겨지고, 기존 정보는 지워지지 않는다."""
    g = guest(client)
    sid = suggest(client, g, name="거창 맷돌 순두부집").json()["id"]
    conn.rollback()
    seed_id = conn.execute("SELECT id FROM restaurants WHERE name = %s", [SEED]).fetchone()[0]
    conn.execute("UPDATE restaurants SET address = '부산 남구 유엔로 221' WHERE id = %s", [seed_id])
    review.apply_rows(conn, [{"id": str(sid), "action": f"merge:{seed_id}"}])
    conn.commit()
    assert conn.execute("SELECT address FROM restaurants WHERE id = %s", [seed_id]).fetchone()[0] == "부산 남구 유엔로 221"
    assert conn.execute("SELECT restaurant_id, status FROM restaurant_reports").fetchall() == [(seed_id, "accepted")]
    conn.execute("UPDATE restaurants SET address = NULL WHERE id = %s", [seed_id])
    conn.commit()


# --- 가격 제보 -------------------------------------------------------------------------

def seed_id(conn):
    conn.rollback()
    return conn.execute("SELECT id FROM restaurants WHERE name = %s", [SEED]).fetchone()[0]


def report(client, g, rid, **kw):
    return client.post(f"/api/restaurants/{rid}/price-reports",
                       json={"menu": "맷돌순두부", "price_krw": 11000, "price_per_person": True, **kw}, headers=auth(g))


def test_price_report_does_not_change_price_until_reviewed(client, conn, clean):
    rid, g = seed_id(conn), guest(client)
    r = report(client, g, rid, note="12월부터 올랐어요")
    assert r.status_code == 201
    assert (r.json()["price_krw"], r.json()["reporters"], r.json()["status"]) == (11000, 1, "pending")
    hit = next(x for x in client.get("/api/restaurants").json() if x["id"] == rid)
    assert hit["price_krw"] == 10000  # 그대로
    assert mine(client, g, "/api/me/price-reports")[0]["restaurant_name"] == SEED


def test_price_report_resubmit_updates_instead_of_stacking(client, conn, clean):
    rid, g = seed_id(conn), guest(client)
    report(client, g, rid)
    r = report(client, g, rid, price_krw=10500)
    assert r.status_code == 200 and r.json()["reporters"] == 1 and r.json()["price_krw"] == 10500


def test_price_report_needs_active_restaurant_and_price(client, conn, clean):
    g = guest(client)
    sid = suggest(client, g).json()["id"]                    # 검토 대기 후보에는 가격 제보를 받지 않는다
    assert report(client, g, sid).status_code == 404
    assert report(client, g, 999999).status_code == 404
    assert report(client, g, seed_id(conn), price_krw=None).status_code == 422
    assert client.post(f"/api/restaurants/{seed_id(conn)}/price-reports",
                       json={"menu": "x", "price_krw": 1000}).status_code == 401


def test_price_report_daily_limit(client, conn, clean):
    g = guest(client)
    ids = [r[0] for r in conn.execute("SELECT id FROM restaurants WHERE status = 'active' ORDER BY id LIMIT 11")]
    conn.rollback()
    for rid in ids[:10]:
        assert report(client, g, rid).status_code == 201
    assert report(client, g, ids[10]).status_code == 429
    assert report(client, g, ids[0], price_krw=12000).status_code == 200  # 고쳐 쓰기는 제한에 안 걸린다


def test_price_review_accept_and_dismiss(client, conn, clean):
    rid = seed_id(conn)
    other = conn.execute("SELECT id FROM restaurants WHERE status = 'active' AND id <> %s ORDER BY id LIMIT 1",
                         [rid]).fetchone()[0]
    conn.rollback()
    a, b, c = guest(client, "가"), guest(client, "나"), guest(client, "다")
    report(client, a, rid, price_krw=11000)
    report(client, b, rid, price_krw=11500, note="세트 아님")
    report(client, c, other, price_krw=5000)
    rows = review.price_export_rows(conn)
    assert [r["restaurant_id"] for r in rows] == [rid, other]          # 제보한 사람이 많은 곳부터
    top = rows[0]
    assert (top["current_price_krw"], top["current_verified"], top["reporters"]) == (10000, "Y", 2)
    assert top["reports"] == "맷돌순두부 11,000원(1인) | 맷돌순두부 11,500원(1인) - 세트 아님"

    counts = review.price_apply_rows(conn, [{**top, "action": "accept", "price_krw": "11000", "price_per_person": "Y"},
                                            {**rows[1], "action": "dismiss"}])
    conn.commit()
    assert counts == {"accept": 1, "dismiss": 1}
    assert conn.execute("SELECT menu, price_krw, price_verified, price_per_person FROM restaurants WHERE id = %s",
                        [rid]).fetchone() == ("맷돌순두부", 11000, True, True)   # menu 칸을 비우면 기존 메뉴 유지
    assert [s for s, in conn.execute("SELECT status FROM restaurant_reports ORDER BY id")] == ["accepted", "accepted", "dismissed"]
    assert mine(client, b, "/api/me/price-reports")[0]["status"] == "accepted"
    assert review.price_export_rows(conn) == []


def test_price_review_requires_confirmed_values(client, conn, clean):
    rid = seed_id(conn)
    report(client, guest(client), rid)
    top = review.price_export_rows(conn)[0]
    with pytest.raises(review.ReviewError) as e:
        review.price_apply_rows(conn, [{**top, "action": "accept"}])   # 제보 값을 그대로 믿고 accept 불가
    assert len(e.value.errors) == 2
    conn.rollback()
    assert conn.execute("SELECT price_krw FROM restaurants WHERE id = %s", [rid]).fetchone()[0] == 10000
