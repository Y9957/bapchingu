"""3단계: 게스트 계정과 모집글 참여 API."""
import threading

import httpx
import pytest


def guest(client, nickname="테스트게스트"):
    r = client.post("/api/guests", json={"nickname": nickname, "department": "경영학과"})
    assert r.status_code == 201, r.text
    return r.json()


def auth(g):
    return {"Authorization": f"Bearer {g['token']}"}


# --- 게스트 계정 ---------------------------------------------------------------

def test_create_guest_returns_token_and_stores_only_hash(client, conn):
    g = guest(client)
    assert set(g) == {"user_id", "nickname", "token"}
    assert len(g["token"]) >= 40
    stored = conn.execute("SELECT token_hash FROM sessions WHERE user_id = %s", [g["user_id"]]).fetchone()[0]
    assert stored != g["token"] and len(stored) == 64  # 원문이 아니라 SHA-256 해시


@pytest.mark.parametrize("body", [{"nickname": ""}, {"nickname": "가" * 21}, {}])
def test_create_guest_validates_nickname(client, body):
    assert client.post("/api/guests", json=body).status_code == 422


# --- 참여 -----------------------------------------------------------------------

def test_join_success(client, make_post):
    pid = make_post(capacity=4, joined=1)
    g = guest(client)
    r = client.post(f"/api/posts/{pid}/join", headers=auth(g))
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["joined"] == 2 and p["joined_by_me"] is True and p["status"] == "open"

    # 같은 사람이 조회하면 joined_by_me, 다른 사람이나 토큰 없이 조회하면 false
    assert client.get(f"/api/posts/{pid}", headers=auth(g)).json()["joined_by_me"] is True
    assert client.get(f"/api/posts/{pid}").json()["joined_by_me"] is False
    assert client.get(f"/api/posts/{pid}", headers=auth(guest(client))).json()["joined_by_me"] is False


def test_join_last_seat_marks_post_full(client, make_post):
    pid = make_post(capacity=3, joined=2)
    r = client.post(f"/api/posts/{pid}/join", headers=auth(guest(client)))
    assert r.status_code == 200
    assert r.json()["joined"] == 3 and r.json()["status"] == "full"


def test_join_full_post_is_409(client, make_post):
    pid = make_post(capacity=2, joined=2)
    r = client.post(f"/api/posts/{pid}/join", headers=auth(guest(client)))
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "full"


def test_join_twice_is_409(client, make_post):
    pid = make_post(capacity=4)
    g = guest(client)
    assert client.post(f"/api/posts/{pid}/join", headers=auth(g)).status_code == 200
    r = client.post(f"/api/posts/{pid}/join", headers=auth(g))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_joined"
    assert client.get(f"/api/posts/{pid}").json()["joined"] == 2  # 한 번만 들어감


@pytest.mark.parametrize("status", ["closed", "cancelled"])
def test_join_closed_post_is_409(client, make_post, status):
    pid = make_post(capacity=4, status=status)
    r = client.post(f"/api/posts/{pid}/join", headers=auth(guest(client)))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "closed"


def test_join_past_post_is_409(client, make_post):
    pid = make_post(capacity=4, hours_from_now=-1)
    r = client.post(f"/api/posts/{pid}/join", headers=auth(guest(client)))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "past"


def test_join_missing_post_is_404(client):
    r = client.post("/api/posts/999999/join", headers=auth(guest(client)))
    assert r.status_code == 404


def test_join_without_token_is_401(client, make_post):
    pid = make_post(capacity=4)
    r = client.post(f"/api/posts/{pid}/join")
    assert r.status_code == 401 and r.json()["detail"]["code"] == "login_required"


@pytest.mark.parametrize("header", ["Bearer no-such-token", "Basic abc", "Bearer"])
def test_join_with_bad_token_is_401(client, make_post, header):
    pid = make_post(capacity=4)
    r = client.post(f"/api/posts/{pid}/join", headers={"Authorization": header})
    assert r.status_code == 401 and r.json()["detail"]["code"] == "invalid_token"


def test_list_ignores_bad_token(client):
    """토큰이 지워진 뒤(예: DB 재적재)에도 목록은 보여야 한다."""
    r = client.get("/api/posts", params={"limit": 1}, headers={"Authorization": "Bearer no-such-token"})
    assert r.status_code == 200 and r.json()[0]["joined_by_me"] is False


# --- 동시 참여 (경쟁 상태) ---------------------------------------------------------

@pytest.mark.parametrize("round_", range(5))
def test_concurrent_join_never_exceeds_capacity(live_server, make_post, conn, round_):
    """남은 자리 1개에 게스트 12명이 동시에 참여 요청 -> 정확히 1명만 성공해야 한다.

    실제 uvicorn 서버에 스레드 12개가 Barrier로 동시에 HTTP 요청을 보낸다.
    """
    pid = make_post(capacity=4, joined=3)
    with httpx.Client(base_url=live_server) as c:
        guests = [guest(c, f"동시{i}") for i in range(12)]

    barrier = threading.Barrier(len(guests))
    results = []

    def attempt(g):
        with httpx.Client(base_url=live_server, timeout=20) as c:
            barrier.wait()
            r = c.post(f"/api/posts/{pid}/join", headers=auth(g))
            results.append((r.status_code, r.json()))

    threads = [threading.Thread(target=attempt, args=(g,)) for g in guests]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [body for code, body in results if code == 200]
    full = [body for code, body in results if code == 409 and body["detail"]["code"] == "full"]
    assert len(ok) == 1, results
    assert len(full) == len(guests) - 1, results
    joined, status = conn.execute(
        "SELECT joined, status FROM post_summary WHERE id = %s", [pid]).fetchone()
    assert (joined, status) == (4, "full")
