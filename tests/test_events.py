"""4단계: 이벤트 로깅과 퍼널 쿼리."""
import uuid

import pytest

from conftest import ROOT
from test_join import auth, guest


def events(conn, **where):
    conn.rollback()
    cond = " AND ".join(f"{k} = %s" for k in where) or "true"
    return conn.execute(
        f"SELECT source, name, visitor_id::text, user_id::text, post_id, props FROM events WHERE {cond} ORDER BY id",
        list(where.values()),
    ).fetchall()


def vh(visitor, g=None):
    h = {"X-Visitor-Id": visitor}
    if g:
        h.update(auth(g))
    return h


# --- 서버 이벤트: 성공한 쓰기만, 같은 트랜잭션에서 ---------------------------------------

def test_guest_and_join_events_carry_visitor_user_and_post(client, make_post, conn):
    visitor = str(uuid.uuid4())
    g = client.post("/api/guests", json={"nickname": "로그"}, headers={"X-Visitor-Id": visitor}).json()
    pid = make_post(capacity=4)
    assert client.post(f"/api/posts/{pid}/join", headers=vh(visitor, g)).status_code == 200

    rows = events(conn, visitor_id=visitor)
    assert [(r[0], r[1]) for r in rows] == [("server", "guest_created"), ("server", "post_joined")]
    assert rows[1][3] == g["user_id"] and rows[1][4] == pid


def test_failed_action_leaves_no_event(client, make_post, conn):
    """정원이 찬 글에 참여 실패(409) -> 롤백되므로 post_joined가 남지 않는다."""
    visitor = str(uuid.uuid4())
    pid = make_post(capacity=2, joined=2)
    g = guest(client)
    assert client.post(f"/api/posts/{pid}/join", headers=vh(visitor, g)).status_code == 409
    assert events(conn, visitor_id=visitor, name="post_joined") == []


def test_repeated_requests_log_once(client, make_post, conn):
    """같은 요청을 다시 보내도 상태가 안 바뀌면 이벤트도 한 번만."""
    visitor = str(uuid.uuid4())
    host, a = guest(client, "호"), guest(client, "가")
    pid = make_post(capacity=4, host=host["user_id"], joined=2, members=[a["user_id"]], hours_from_now=3)
    for _ in range(2):
        client.post(f"/api/posts/{pid}/deposit", headers=vh(visitor, a))
        client.post("/api/blocks", json={"user_id": host["user_id"]}, headers=vh(visitor, a))
    names = [r[1] for r in events(conn, visitor_id=visitor)]
    assert names.count("deposit_held") == 1 and names.count("user_blocked") == 1


def test_block_event_does_not_record_target(client, conn):
    visitor = str(uuid.uuid4())
    a, b = guest(client, "가"), guest(client, "나")
    client.post("/api/blocks", json={"user_id": b["user_id"]}, headers=vh(visitor, a))
    (row,) = events(conn, visitor_id=visitor, name="user_blocked")
    assert row[5] == {} and b["user_id"] not in str(row)


def test_full_flow_events(client, make_post, conn, confirm_in_db):
    visitor = str(uuid.uuid4())
    a = guest(client, "가")
    pid = make_post(capacity=4, joined=2, members=[a["user_id"]], hours_from_now=-1)
    confirm_in_db(pid)
    host = client.get(f"/api/posts/{pid}").json()["host"]["id"]
    client.post(f"/api/posts/{pid}/complete", headers=vh(visitor, a))
    client.post(f"/api/posts/{pid}/complete", headers=vh(visitor, a))  # 두 번째는 기록 안 됨
    client.post(f"/api/posts/{pid}/ratings", json={"ratee_id": host, "score": "bad"}, headers=vh(visitor, a))
    rows = events(conn, visitor_id=visitor)
    assert [r[1] for r in rows] == ["meal_completed", "rating_submitted"]
    assert rows[1][5] == {"score": "bad", "status": "pending_review"}


def test_invalid_visitor_header_is_ignored(client, conn):
    g = client.post("/api/guests", json={"nickname": "헤더"}, headers={"X-Visitor-Id": "not-a-uuid"})
    assert g.status_code == 201
    (row,) = events(conn, user_id=g.json()["user_id"], name="guest_created")
    assert row[2] is None


# --- 화면 이벤트 ------------------------------------------------------------------------

def send(client, body, g=None):
    return client.post("/api/events", json=body, headers=auth(g) if g else {})


def test_client_events_are_stored(client, make_post, conn):
    visitor = str(uuid.uuid4())
    pid = make_post(capacity=4)
    r = send(client, {"visitor_id": visitor, "events": [
        {"name": "app_opened"},
        {"name": "tab_viewed", "props": {"tab": "find"}},
        {"name": "post_viewed", "post_id": pid, "props": {"from": "list"}},
        {"name": "post_viewed", "post_id": 999999},          # 없는 글 id는 NULL로 저장
        {"name": "join_failed", "post_id": pid, "props": {"code": "full"}},
    ]})
    assert r.status_code == 202 and r.json() == {"accepted": 5}
    rows = events(conn, visitor_id=visitor)
    assert [(r[0], r[1], r[4]) for r in rows] == [
        ("client", "app_opened", None), ("client", "tab_viewed", None), ("client", "post_viewed", pid),
        ("client", "post_viewed", None), ("client", "join_failed", pid)]
    assert all(r[3] is None for r in rows)  # 토큰 없이 보내면 user_id 없음


def test_client_events_attach_user_when_token_sent(client, conn):
    visitor, g = str(uuid.uuid4()), guest(client)
    send(client, {"visitor_id": visitor, "events": [{"name": "app_opened"}]}, g)
    assert events(conn, visitor_id=visitor)[0][3] == g["user_id"]


def test_long_prop_values_are_truncated(client, conn):
    visitor = str(uuid.uuid4())
    send(client, {"visitor_id": visitor, "events": [{"name": "filter_changed", "props": {"filter": "가" * 100}}]})
    assert events(conn, visitor_id=visitor)[0][5] == {"filter": "가" * 40}


@pytest.mark.parametrize("event", [
    {"name": "post_joined"},                         # 서버 전용 이름은 화면이 보낼 수 없다
    {"name": "something_else"},
    {"name": "tab_viewed", "props": {"email": "x"}},  # 정해지지 않은 속성
])
def test_client_cannot_send_unknown_or_server_events(client, event, conn):
    visitor = str(uuid.uuid4())
    r = send(client, {"visitor_id": visitor, "events": [{"name": "app_opened"}, event]})
    assert r.status_code == 422
    assert events(conn, visitor_id=visitor) == []  # 하나라도 틀리면 전부 거부


@pytest.mark.parametrize("body", [
    {"visitor_id": "not-a-uuid", "events": [{"name": "app_opened"}]},
    {"visitor_id": str(uuid.uuid4()), "events": []},
    {"visitor_id": str(uuid.uuid4()), "events": [{"name": "app_opened"}] * 21},
    {"visitor_id": str(uuid.uuid4()), "events": [{"name": "tab_viewed", "props": {"tab": {"nested": 1}}}]},
])
def test_client_event_body_validation(client, body):
    assert send(client, body).status_code == 422


# --- 퍼널 쿼리 ---------------------------------------------------------------------------

def test_funnel_sql_counts_each_step(conn):
    """이벤트를 비운 트랜잭션 안에 시나리오를 넣고 db/funnel.sql 결과를 확인한 뒤 되돌린다.

    방문자 4명: 모두 앱을 열고, 3명이 상세를 보고, 2명(A, B)이 같은 글에 참여해 예치.
    A가 확정하고 식사 완료, A만 평가.
    """
    conn.rollback()
    post = conn.execute("SELECT id FROM posts LIMIT 1").fetchone()[0]
    A, B, C, D = (str(uuid.uuid4()) for _ in range(4))
    rows = [(v, "app_opened", None) for v in (A, B, C, D)]
    rows += [(v, "post_viewed", post) for v in (A, B, C)]
    rows += [(v, "post_joined", post) for v in (A, B)] + [(v, "deposit_held", post) for v in (A, B)]
    rows += [(A, "meeting_confirmed", post), (A, "meal_completed", post), (A, "rating_submitted", post)]
    conn.execute("DELETE FROM events")
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO events (source, name, visitor_id, post_id) VALUES ('server', %s, %s, %s)",
            [(n, v, p) for v, n, p in rows],
        )
    result = conn.execute((ROOT / "db" / "funnel.sql").read_text(encoding="utf-8")).fetchall()
    conn.rollback()

    assert [(r[1], r[2]) for r in result] == [
        ("앱 열기", 4), ("모집글 상세 보기", 3), ("참여", 2), ("예약금 예치", 2),
        ("약속 확정", 2), ("식사 완료", 2), ("평가", 1)]   # 확정·완료는 참여자 B에게도 '도달'
    assert float(result[2][3]) == 50.0 and float(result[6][4]) == 50.0
