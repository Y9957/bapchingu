"""3단계: 예약금 예치와 약속 확정. 실제 결제 없이 상태만 기록한다."""
import psycopg
import pytest

from test_join import auth, guest


@pytest.fixture
def upcoming(client, make_post):
    """3시간 뒤 약속: 게스트 host가 만들고 게스트 a가 참여 (2/4명)."""
    host, a = guest(client, "호스트"), guest(client, "가")
    pid = make_post(capacity=4, host=host["user_id"], joined=2, members=[a["user_id"]], hours_from_now=3)
    return {"pid": pid, "host": host, "a": a}


def deposit(client, pid, g):
    return client.post(f"/api/posts/{pid}/deposit", headers=auth(g))


def confirm(client, pid, g):
    return client.post(f"/api/posts/{pid}/confirm", headers=auth(g))


# --- 예치 ----------------------------------------------------------------------------

def test_deposit_is_recorded_and_idempotent(client, upcoming):
    r = deposit(client, upcoming["pid"], upcoming["a"])
    assert r.status_code == 201
    assert r.json() == {"post_id": upcoming["pid"], "appointment_status": "pending_deposit",
                        "my_deposit": "held", "deposits_held": 1, "joined": 2, "amount": 3000}
    again = deposit(client, upcoming["pid"], upcoming["a"])
    assert again.status_code == 200 and again.json()["deposits_held"] == 1  # 두 번 예치되지 않는다


def test_deposit_requires_participant_and_token(client, upcoming):
    r = deposit(client, upcoming["pid"], guest(client, "남"))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_participant"
    assert client.post(f"/api/posts/{upcoming['pid']}/deposit").status_code == 401
    assert deposit(client, 999999, upcoming["a"]).status_code == 404


def test_cannot_deposit_after_meet_time(client, make_post):
    g = guest(client)
    pid = make_post(capacity=4, members=[g["user_id"]], joined=2, hours_from_now=-1)
    r = deposit(client, pid, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "past"


def test_cannot_deposit_on_cancelled_post(client, make_post):
    g = guest(client)
    pid = make_post(capacity=4, members=[g["user_id"]], joined=2, status="cancelled")
    r = deposit(client, pid, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "closed"


def test_db_rejects_deposit_from_non_participant(conn, upcoming):
    """API를 거치지 않아도, 참여자가 아니면 DB 외래키가 예치를 거부한다."""
    outsider = conn.execute("INSERT INTO users (nickname) VALUES ('밖') RETURNING id").fetchone()[0]
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("INSERT INTO deposits (post_id, user_id, amount) VALUES (%s, %s, 3000)",
                     [upcoming["pid"], outsider])
    conn.rollback()


# --- 확정 ----------------------------------------------------------------------------

def test_confirm_requires_everyone_deposited(client, upcoming):
    deposit(client, upcoming["pid"], upcoming["a"])
    r = confirm(client, upcoming["pid"], upcoming["a"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "waiting_deposits"
    assert "1명" in r.json()["detail"]["message"]


def test_confirm_closes_recruiting(client, upcoming):
    pid = upcoming["pid"]
    deposit(client, pid, upcoming["a"])
    deposit(client, pid, upcoming["host"])
    r = confirm(client, pid, upcoming["host"])
    assert r.status_code == 200
    assert r.json()["appointment_status"] == "confirmed" and r.json()["deposits_held"] == 2
    assert confirm(client, pid, upcoming["a"]).status_code == 200  # 다시 눌러도 같은 결과

    # 모집이 끝났으므로 새 참여는 거부되고, 다른 사람 목록에서는 빠진다
    late = guest(client, "늦음")
    j = client.post(f"/api/posts/{pid}/join", headers=auth(late))
    assert j.status_code == 409 and j.json()["detail"]["code"] == "closed"
    others = {p["id"] for p in client.get("/api/posts", params={"limit": 200}, headers=auth(late)).json()}
    assert pid not in others
    # 참여자에게는 내 약속으로 계속 보인다
    mine = {p["id"]: p for p in client.get("/api/posts", params={"limit": 200},
                                          headers=auth(upcoming["a"])).json()}
    assert mine[pid]["status"] == "closed" and mine[pid]["joined_by_me"] is True


def test_confirm_alone_is_409(client, make_post):
    g = guest(client)
    pid = make_post(capacity=4, host=g["user_id"], joined=1)
    deposit(client, pid, g)
    r = confirm(client, pid, g)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "alone"


def test_confirm_requires_participant(client, upcoming):
    r = confirm(client, upcoming["pid"], guest(client, "남"))
    assert r.status_code == 403


def test_joining_after_deposits_blocks_confirm_until_new_member_deposits(client, upcoming):
    """둘 다 예치한 뒤 새 사람이 참여하면, 그 사람도 예치해야 확정된다."""
    pid = upcoming["pid"]
    deposit(client, pid, upcoming["a"])
    deposit(client, pid, upcoming["host"])
    newbie = guest(client, "새")
    assert client.post(f"/api/posts/{pid}/join", headers=auth(newbie)).status_code == 200
    r = confirm(client, pid, upcoming["host"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "waiting_deposits"
    deposit(client, pid, newbie)
    assert confirm(client, pid, upcoming["host"]).status_code == 200


# --- 내 약속 목록에 보이는 상태 ---------------------------------------------------------

def test_meals_show_deposit_state_for_upcoming(client, upcoming):
    pid = upcoming["pid"]
    deposit(client, pid, upcoming["a"])
    meals = {m["post"]["id"]: m for m in client.get("/api/me/meals", headers=auth(upcoming["a"])).json()}
    m = meals[pid]
    assert m["is_past"] is False
    assert (m["appointment_status"], m["my_deposit"], m["deposits_held"]) == ("pending_deposit", "held", 1)
    other = {x["post"]["id"]: x for x in client.get("/api/me/meals", headers=auth(upcoming["host"])).json()}
    assert other[pid]["my_deposit"] is None and other[pid]["deposits_held"] == 1


def test_full_flow_deposit_confirm_complete_rate(client, upcoming, conn):
    """예치 -> 확정 -> (약속 시각 지남) -> 식사 완료(예약금 반환) -> 평가."""
    pid, host, a = upcoming["pid"], upcoming["host"], upcoming["a"]
    deposit(client, pid, host)
    deposit(client, pid, a)
    assert confirm(client, pid, a).status_code == 200

    # 시간이 지난 것으로 만든다
    conn.execute("UPDATE posts SET meet_at = now() - interval '1 hour' WHERE id = %s", [pid])
    conn.commit()

    assert client.post(f"/api/posts/{pid}/complete", headers=auth(a)).status_code == 200
    m = next(x for x in client.get("/api/me/meals", headers=auth(a)).json() if x["post"]["id"] == pid)
    assert (m["is_past"], m["appointment_status"], m["my_deposit"], m["deposits_held"]) == \
        (True, "completed", "returned", 0)
    conn.execute("UPDATE users SET verified_at = now() WHERE id = %s", [a["user_id"]])
    conn.commit()
    r = client.post(f"/api/posts/{pid}/ratings", json={"ratee_id": host["user_id"], "score": "good"},
                    headers=auth(a))
    assert r.status_code == 201 and r.json()["ratee_bapkg"] == 53
