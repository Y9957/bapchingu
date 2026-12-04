"""내 계정과 기록 삭제."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from conftest import ROOT


@pytest.fixture
def people(client, conn):
    made = []

    def make(name="지울사람", **headers):
        g = client.post("/api/guests", json={"nickname": name, "department": "비밀학과", "school": "경성대"}, headers=headers).json()
        made.append(g["user_id"])
        return {**g, "h": {"Authorization": "Bearer " + g["token"]}}
    yield make
    conn.rollback()
    for u in made:
        conn.execute("DELETE FROM posts WHERE host_id = %s", [u])
        conn.execute("DELETE FROM participants WHERE user_id = %s", [u])
        conn.execute("DELETE FROM feedback WHERE user_id = %s", [u])
        conn.execute("DELETE FROM restaurant_reports WHERE user_id = %s", [u])
        conn.execute("DELETE FROM users WHERE id = %s", [u])
    conn.commit()


def new_post(client, g, hours=24, capacity=3):
    r = client.post("/api/posts", headers=g["h"], json={
        "title": "비밀제목", "place": "비밀장소", "description": "비밀설명", "capacity": capacity,
        "meet_at": (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def remove(client, g):
    return client.delete("/api/me", headers=g["h"])


def one(conn, sql, *args):
    conn.rollback()
    return conn.execute(sql, args).fetchone()


def test_alone_user_disappears_completely(client, conn, people):
    visitor = str(uuid4())
    g = people(**{"X-Visitor-Id": visitor})
    pid = new_post(client, g)
    assert client.post("/api/feedback", headers=g["h"], json={"ease": 5, "intent": "yes", "good": "비밀의견", "bad": ""}).status_code == 201
    assert client.post("/api/events", json={"visitor_id": visitor, "events": [{"name": "app_opened"}]}).status_code < 300
    assert one(conn, "SELECT count(*) FROM events WHERE visitor_id = %s", visitor)[0] >= 2
    name = "지울맛집" + visitor[:6]
    r = client.post("/api/restaurants/suggestions", headers=g["h"], json={
        "name": name, "area": "경성대 주변", "category": "한식", "reason": "비밀이유로 추천합니다"})
    assert r.status_code == 201, r.text
    assert remove(client, g).status_code == 204
    uid = g["user_id"]
    assert one(conn, "SELECT count(*) FROM users WHERE id = %s", uid)[0] == 0
    assert one(conn, "SELECT count(*) FROM posts WHERE id = %s", pid)[0] == 0
    assert one(conn, "SELECT count(*) FROM events WHERE visitor_id = %s", visitor)[0] == 0
    assert one(conn, "SELECT count(*) FROM feedback WHERE good = '비밀의견'")[0] == 0
    assert one(conn, "SELECT count(*) FROM restaurants WHERE name = %s", name)[0] == 0
    assert client.get("/api/me", headers=g["h"]).status_code == 401
    assert remove(client, g).status_code == 401


def test_suggestion_supported_by_others_stays(client, conn, people):
    a, b = people(), people("남을사람")
    area, category = conn.execute("SELECT area, category FROM restaurants WHERE status = 'active' LIMIT 1").fetchone()
    body = {"name": "함께추천" + a["user_id"][:6], "area": area, "category": category, "reason": "둘이 같이 추천한 곳입니다"}
    assert client.post("/api/restaurants/suggestions", headers=a["h"], json=body).status_code == 201
    assert client.post("/api/restaurants/suggestions", headers=b["h"], json=body).status_code == 200
    remove(client, a)
    assert one(conn, "SELECT count(*) FROM restaurants WHERE name = %s", body["name"])[0] == 1
    remove(client, b)
    assert one(conn, "SELECT count(*) FROM restaurants WHERE name = %s", body["name"])[0] == 0


def test_hosted_open_post_is_cancelled_and_text_removed(client, conn, people):
    host, other = people(), people("남을사람")
    pid = new_post(client, host)
    client.post(f"/api/posts/{pid}/join", headers=other["h"])
    client.post(f"/api/posts/{pid}/deposit", headers=other["h"])
    assert remove(client, host).status_code == 204
    assert one(conn, "SELECT title, description, place_text, status FROM posts WHERE id = %s", pid) == ("삭제된 글", None, None, "cancelled")
    assert one(conn, "SELECT status FROM deposits WHERE post_id = %s AND user_id = %s", pid, other["user_id"])[0] == "returned"
    assert one(conn, "SELECT nickname, school, department, verified_hash FROM users WHERE id = %s", host["user_id"]) == ("탈퇴한 사용자", None, None, None)


def test_leaving_a_full_post_reopens_the_seat(client, conn, people):
    host, me = people("남을사람"), people()
    pid = new_post(client, host, capacity=2)
    client.post(f"/api/posts/{pid}/join", headers=me["h"])
    assert one(conn, "SELECT status FROM posts WHERE id = %s", pid)[0] == "full"
    assert remove(client, me).status_code == 204
    assert one(conn, "SELECT status, joined, title FROM post_summary WHERE id = %s", pid) == ("open", 1, "비밀제목")
    assert one(conn, "SELECT count(*) FROM users WHERE id = %s", me["user_id"])[0] == 0


def test_confirmed_meeting_blocks_until_it_is_past(client, conn, people):
    host, me = people("남을사람"), people()
    pid = new_post(client, host, capacity=2)
    client.post(f"/api/posts/{pid}/join", headers=me["h"])
    for g in (host, me):
        client.post(f"/api/posts/{pid}/deposit", headers=g["h"])
    assert client.post(f"/api/posts/{pid}/confirm", headers=me["h"]).status_code == 200
    for g in (host, me):
        r = remove(client, g)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "confirmed_meeting")
    assert client.get("/api/me", headers=me["h"]).json()["nickname"] == "지울사람"
    conn.rollback()
    conn.execute("UPDATE posts SET meet_at = now() - interval '1 hour' WHERE id = %s", [pid])
    conn.commit()
    assert remove(client, me).status_code == 204
    # 함께한 약속은 상대 기록이라 남고, 이름만 사라진다
    assert one(conn, "SELECT count(*) FROM participants WHERE post_id = %s", pid)[0] == 2
    assert one(conn, "SELECT nickname FROM users WHERE id = %s", me["user_id"])[0] == "탈퇴한 사용자"


def test_rating_given_to_others_stays_and_school_account_is_freed(client, conn, people):
    host, me = people("남을사람"), people()
    pid = new_post(client, host, capacity=2)
    client.post(f"/api/posts/{pid}/join", headers=me["h"])
    conn.rollback()
    conn.execute("UPDATE posts SET meet_at = now() - interval '1 hour', status = 'closed' WHERE id = %s", [pid])
    conn.execute("INSERT INTO appointments (post_id, status, completed_at) VALUES (%s, 'completed', now()) "
                 "ON CONFLICT (post_id) DO UPDATE SET status = 'completed', completed_at = now()", [pid])
    conn.execute("UPDATE users SET verified_at = now(), verified_hash = %s WHERE id = %s", ["h" + me["user_id"], me["user_id"]])
    conn.commit()
    assert client.post(f"/api/posts/{pid}/ratings", headers=me["h"], json={"ratee_id": host["user_id"], "score": "good"}).status_code in (200, 201)
    assert remove(client, me).status_code == 204
    assert one(conn, "SELECT bapkg FROM users WHERE id = %s", host["user_id"])[0] == 53
    assert one(conn, "SELECT count(*) FROM ratings WHERE rater_id = %s", me["user_id"])[0] == 1
    assert one(conn, "SELECT verified_at, verified_hash, bapkg FROM users WHERE id = %s", me["user_id"]) == (None, None, 50)


def test_blocks_and_every_session_are_removed(client, conn, people):
    me, other = people(), people("남을사람")
    conn.rollback()
    # 함께한 지난 약속이 있어 사용자 행이 남는 경우에도 차단은 양쪽 다 지워져야 한다
    pid = new_post(client, other)
    assert client.post(f"/api/posts/{pid}/join", headers=me["h"]).status_code in (200, 201)
    client.post("/api/blocks", headers=me["h"], json={"user_id": other["user_id"]})
    client.post("/api/blocks", headers=other["h"], json={"user_id": me["user_id"]})
    conn.execute("UPDATE posts SET meet_at = now() - interval '1 hour' WHERE id = %s", [pid])
    conn.execute("INSERT INTO sessions (token_hash, user_id) VALUES (%s, %s)", ["x" + me["user_id"], me["user_id"]])
    conn.commit()
    assert remove(client, me).status_code == 204
    assert one(conn, "SELECT count(*) FROM blocks WHERE %s::uuid IN (user_id, blocked_id)", me["user_id"])[0] == 0
    assert one(conn, "SELECT count(*) FROM sessions WHERE user_id = %s", me["user_id"])[0] == 0
    assert client.get("/api/me", headers=other["h"]).status_code == 200


def test_deleting_while_others_join_never_deadlocks(client, conn, people):
    host = people()
    pid = new_post(client, host, capacity=4)
    joiners = [people(f"남을사람{i}") for i in range(5)]
    with ThreadPoolExecutor(6) as ex:
        joins = [ex.submit(client.post, f"/api/posts/{pid}/join", headers=j["h"]) for j in joiners]
        gone = ex.submit(remove, client, host)
        codes = {f.result().status_code for f in joins} | {gone.result().status_code}
    assert codes <= {200, 201, 204, 404, 409}
    left = one(conn, "SELECT status FROM posts WHERE id = %s", pid)
    assert left is None or left[0] == "cancelled"


def test_every_table_with_a_user_is_covered(conn):
    """사람을 가리키는 열이 새로 생기면 삭제에서도 다루도록 알려 준다."""
    conn.rollback()
    cols = {f"{t}.{c}" for t, c in conn.execute("""
        SELECT conrelid::regclass::text, a.attname FROM pg_constraint k
        JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = ANY (k.conkey)
        WHERE k.contype = 'f' AND k.confrelid = 'users'::regclass""")}
    assert cols == {"sessions.user_id", "free_slots.user_id", "restaurant_reports.user_id", "posts.host_id",
                    "participants.user_id", "messages.sender_id", "ratings.rater_id", "ratings.ratee_id",
                    "blocks.user_id", "blocks.blocked_id", "reports.reporter_id", "reports.target_id",
                    "saved_friends.user_id", "saved_friends.friend_id", "restaurant_votes.user_id",
                    "feedback.user_id", "events.user_id"}


def test_privacy_page_is_served_and_linked(client):
    r = client.get("/privacy.html")
    assert r.status_code == 200 and "개인정보처리방침" in r.text
    assert "/privacy.html" in (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
