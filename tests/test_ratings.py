"""3단계: 식사 완료 확인과 사람 단위 평가."""
import uuid

import pytest

from test_join import auth, guest


@pytest.fixture
def meal(client, make_post, confirm_in_db):
    """2시간 전에 끝난, 모두 예치하고 확정된 약속: 데모 호스트 + 게스트 a, b가 참여."""
    a, b = guest(client, "가"), guest(client, "나")
    pid = make_post(capacity=4, joined=3, members=[a["user_id"], b["user_id"]], hours_from_now=-2)
    confirm_in_db(pid)
    host = client.get(f"/api/posts/{pid}").json()["host"]["id"]
    return {"pid": pid, "a": a, "b": b, "host": host}


def complete(client, pid, g):
    return client.post(f"/api/posts/{pid}/complete", headers=auth(g))


def rate(client, pid, g, ratee, score):
    return client.post(f"/api/posts/{pid}/ratings", json={"ratee_id": ratee, "score": score}, headers=auth(g))


def bapkg(conn, user_id):
    conn.rollback()
    return conn.execute("SELECT bapkg FROM users WHERE id = %s", [user_id]).fetchone()[0]


# --- 내 정보·지난 약속 ---------------------------------------------------------------

def test_me(client):
    assert client.get("/api/me").status_code == 401
    g = guest(client, "나야")
    me = client.get("/api/me", headers=auth(g)).json()
    assert me == {"user_id": g["user_id"], "nickname": "나야", "school": None, "verified": False, "department": "경영학과", "bapkg": 50}


def test_my_meals_lists_past_meals_with_other_members(client, meal):
    meals = client.get("/api/me/meals", headers=auth(meal["a"])).json()
    m = next(x for x in meals if x["post"]["id"] == meal["pid"])
    assert m["is_past"] is True
    assert m["appointment_status"] == "confirmed" and m["completed_at"] is None
    ids = {x["user_id"] for x in m["members"]}
    assert ids == {meal["host"], meal["b"]["user_id"]}  # 나는 빠진다
    assert all(x["my_score"] is None for x in m["members"])


def test_my_meals_includes_upcoming_but_not_others(client, make_post):
    g = guest(client)
    future = make_post(capacity=4, members=[g["user_id"]], joined=2, hours_from_now=5)
    not_mine = make_post(capacity=4, hours_from_now=-2)
    meals = {m["post"]["id"]: m for m in client.get("/api/me/meals", headers=auth(g)).json()}
    assert meals[future]["is_past"] is False   # 앞으로의 약속도 예치·확정 상태를 위해 함께 준다
    assert not_mine not in meals


# --- 인증한 사람만 평가 ------------------------------------------------------------------

@pytest.mark.parametrize("score", ["good", "normal", "bad"])
def test_unverified_cannot_rate(client, meal, conn, score):
    """인증하지 않으면 어떤 평가도 저장되지 않고, 상대 점수와 이벤트도 그대로다."""
    complete(client, meal["pid"], meal["a"])
    conn.execute("UPDATE users SET verified_at = NULL WHERE id = %s", [meal["a"]["user_id"]])
    conn.commit()
    before = bapkg(conn, meal["b"]["user_id"])
    r = rate(client, meal["pid"], meal["a"], meal["b"]["user_id"], score)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "verify_required"
    assert bapkg(conn, meal["b"]["user_id"]) == before
    q = "SELECT (SELECT count(*) FROM ratings WHERE post_id = %s), (SELECT count(*) FROM events WHERE post_id = %s AND name = 'rating_submitted')"
    assert conn.execute(q, [meal["pid"], meal["pid"]]).fetchone() == (0, 0)


def test_choosing_a_school_is_not_verification(client, meal, conn):
    complete(client, meal["pid"], meal["a"])
    conn.execute("UPDATE users SET verified_at = NULL WHERE id = %s", [meal["a"]["user_id"]])
    conn.commit()
    r = client.put("/api/me", json={"nickname": "가", "school": "경성대", "verified": True, "verified_at": "2026-01-01"},
                   headers=auth(meal["a"]))
    assert r.json()["verified"] is False
    assert rate(client, meal["pid"], meal["a"], meal["b"]["user_id"], "good").status_code == 403


def test_verified_can_rate_unverified(client, meal, conn):
    complete(client, meal["pid"], meal["a"])
    conn.execute("UPDATE users SET verified_at = NULL WHERE id = %s", [meal["b"]["user_id"]])
    conn.commit()
    assert client.get("/api/me", headers=auth(meal["a"])).json()["verified"] is True
    assert rate(client, meal["pid"], meal["a"], meal["b"]["user_id"], "good").status_code == 201


# --- 식사 완료 -----------------------------------------------------------------------

def test_complete_meal_is_idempotent(client, meal):
    r = complete(client, meal["pid"], meal["a"])
    assert r.status_code == 200 and r.json()["status"] == "completed"
    first = r.json()["completed_at"]
    r2 = complete(client, meal["pid"], meal["b"])  # 다른 참여자가 다시 눌러도 같다
    assert r2.status_code == 200 and r2.json()["completed_at"] == first


def test_complete_requires_participant(client, meal):
    r = complete(client, meal["pid"], guest(client, "남"))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_participant"


def test_cannot_complete_before_meet_time(client, make_post):
    g = guest(client)
    pid = make_post(capacity=4, members=[g["user_id"]], joined=2, hours_from_now=3)
    r = complete(client, pid, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_yet"


def test_cannot_complete_unconfirmed_meal(client, make_post):
    """예약금 예치·확정 없이 시간만 지난 약속은 식사 완료를 확인할 수 없다."""
    g = guest(client)
    pid = make_post(capacity=4, members=[g["user_id"]], joined=2, hours_from_now=-1)
    r = complete(client, pid, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_confirmed"


def test_complete_returns_deposits(client, meal, conn):
    complete(client, meal["pid"], meal["a"])
    conn.rollback()
    rows = conn.execute("SELECT status, returned_at IS NOT NULL FROM deposits WHERE post_id = %s",
                        [meal["pid"]]).fetchall()
    assert len(rows) == 3 and all(r == ("returned", True) for r in rows)


def test_cannot_complete_alone(client, make_post):
    g = guest(client)
    pid = make_post(capacity=4, host=g["user_id"], joined=1, hours_from_now=-1)
    r = complete(client, pid, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "alone"


@pytest.mark.parametrize("setup", ["cancelled_post", "no_show"])
def test_cannot_complete_closed(client, make_post, conn, setup):
    g = guest(client)
    if setup == "cancelled_post":
        pid = make_post(capacity=4, members=[g["user_id"]], joined=2, hours_from_now=-1, status="cancelled")
    else:
        pid = make_post(capacity=4, members=[g["user_id"]], joined=2, hours_from_now=-1)
        conn.execute("INSERT INTO appointments (post_id, status) VALUES (%s, 'no_show')", [pid])
        conn.commit()
    r = complete(client, pid, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "closed"


def test_complete_missing_post_and_no_token(client):
    assert complete(client, 999999, guest(client)).status_code == 404
    assert client.post("/api/posts/1/complete").status_code == 401


# --- 평가 ----------------------------------------------------------------------------

def test_cannot_rate_before_completion(client, meal):
    r = rate(client, meal["pid"], meal["a"], meal["host"], "good")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_completed"


def test_good_rating_applies_plus_3(client, meal, conn):
    complete(client, meal["pid"], meal["a"])
    before = bapkg(conn, meal["host"])
    r = rate(client, meal["pid"], meal["a"], meal["host"], "good")
    assert r.status_code == 201
    assert r.json() == {"post_id": meal["pid"], "ratee_id": meal["host"], "score": "good",
                        "delta": 3, "status": "applied", "ratee_bapkg": before + 3}
    assert bapkg(conn, meal["host"]) == before + 3
    # 목록의 호스트 밥kg에도 반영된다
    assert client.get(f"/api/posts/{meal['pid']}").json()["host"]["bapkg"] == before + 3


def test_normal_rating_applies_zero(client, meal, conn):
    complete(client, meal["pid"], meal["a"])
    before = bapkg(conn, meal["host"])
    r = rate(client, meal["pid"], meal["a"], meal["host"], "normal")
    assert r.status_code == 201 and r.json()["status"] == "applied" and r.json()["delta"] == 0
    assert bapkg(conn, meal["host"]) == before


def test_bad_rating_waits_for_review(client, meal, conn):
    """낮은 평가는 바로 깎지 않고 검토 대기로 둔다 (사용자 테스트 의견 반영)."""
    complete(client, meal["pid"], meal["a"])
    before = bapkg(conn, meal["host"])
    r = rate(client, meal["pid"], meal["a"], meal["host"], "bad")
    assert r.status_code == 201
    assert r.json()["status"] == "pending_review" and r.json()["delta"] == -3
    assert r.json()["ratee_bapkg"] == before
    assert bapkg(conn, meal["host"]) == before


def test_each_member_rated_once_per_meal(client, meal):
    """프로토타입은 약속당 1회(호스트만) 평가였다. 이제 참여자 각자를 한 번씩 평가한다."""
    complete(client, meal["pid"], meal["a"])
    assert rate(client, meal["pid"], meal["a"], meal["host"], "good").status_code == 201
    assert rate(client, meal["pid"], meal["a"], meal["b"]["user_id"], "normal").status_code == 201
    again = rate(client, meal["pid"], meal["a"], meal["host"], "bad")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "already_rated"
    # 다른 사람(b)도 같은 호스트를 따로 평가할 수 있다
    assert rate(client, meal["pid"], meal["b"], meal["host"], "good").status_code == 201

    m = next(x for x in client.get("/api/me/meals", headers=auth(meal["a"])).json()
             if x["post"]["id"] == meal["pid"])
    scores = {x["user_id"]: (x["my_score"], x["my_rating_status"]) for x in m["members"]}
    assert scores == {meal["host"]: ("good", "applied"), meal["b"]["user_id"]: ("normal", "applied")}
    assert m["appointment_status"] == "completed"


def test_cannot_rate_self(client, meal):
    complete(client, meal["pid"], meal["a"])
    r = rate(client, meal["pid"], meal["a"], meal["a"]["user_id"], "good")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "self"


def test_cannot_rate_someone_not_in_meal(client, meal):
    complete(client, meal["pid"], meal["a"])
    outsider = guest(client, "밖")
    r = rate(client, meal["pid"], meal["a"], outsider["user_id"], "good")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_ratee"
    assert rate(client, meal["pid"], meal["a"], str(uuid.uuid4()), "good").status_code == 400


def test_outsider_cannot_rate(client, meal):
    complete(client, meal["pid"], meal["a"])
    r = rate(client, meal["pid"], guest(client, "밖"), meal["host"], "bad")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_participant"


@pytest.mark.parametrize("body", [{"ratee_id": "x", "score": "good"}, {"score": "good"},
                                  {"ratee_id": str(uuid.uuid4()), "score": "great"}])
def test_rating_body_validation(client, meal, body):
    r = client.post(f"/api/posts/{meal['pid']}/ratings", json=body, headers=auth(meal["a"]))
    assert r.status_code == 422


def test_bapkg_never_exceeds_100(client, meal, conn):
    complete(client, meal["pid"], meal["a"])
    conn.execute("UPDATE users SET bapkg = 99 WHERE id = %s", [meal["host"]])
    conn.commit()
    r = rate(client, meal["pid"], meal["a"], meal["host"], "good")
    assert r.json()["ratee_bapkg"] == 100 and bapkg(conn, meal["host"]) == 100
