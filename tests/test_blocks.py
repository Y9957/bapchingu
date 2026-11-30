"""3단계: 차단 API. 차단은 양방향으로 숨기고, 차단 관계인 사람이 있는 모집글에는 참여할 수 없다."""
import uuid

import pytest

from test_join import auth, guest


def block(client, g, target_id):
    return client.post("/api/blocks", json={"user_id": target_id}, headers=auth(g))


def host_of(client, pid):
    return client.get(f"/api/posts/{pid}").json()["host"]["id"]


def visible_ids(client, g=None):
    headers = auth(g) if g else {}
    return {p["id"] for p in client.get("/api/posts", params={"limit": 200}, headers=headers).json()}


# --- 차단·해제·목록 ---------------------------------------------------------------

def test_block_list_unblock_roundtrip(client, make_post):
    pid = make_post(capacity=4)
    target = host_of(client, pid)
    me = guest(client)

    r = block(client, me, target)
    assert r.status_code == 201
    assert r.json()["user_id"] == target and r.json()["nickname"] == "테스트호스트"

    assert block(client, me, target).status_code == 200          # 다시 보내도 결과가 같다
    assert [b["user_id"] for b in client.get("/api/blocks", headers=auth(me)).json()] == [target]

    assert client.delete(f"/api/blocks/{target}", headers=auth(me)).status_code == 204
    assert client.get("/api/blocks", headers=auth(me)).json() == []
    assert client.delete(f"/api/blocks/{target}", headers=auth(me)).status_code == 204  # 이미 해제돼도 204


def test_block_requires_token(client):
    assert client.get("/api/blocks").status_code == 401
    assert client.post("/api/blocks", json={"user_id": str(uuid.uuid4())}).status_code == 401
    assert client.delete(f"/api/blocks/{uuid.uuid4()}").status_code == 401


def test_cannot_block_self(client):
    me = guest(client)
    r = block(client, me, me["user_id"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "self"


def test_block_unknown_user_is_404(client):
    r = block(client, guest(client), str(uuid.uuid4()))
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"


@pytest.mark.parametrize("bad", ["not-a-uuid", "", 123])
def test_block_invalid_id_is_422(client, bad):
    assert client.post("/api/blocks", json={"user_id": bad}, headers=auth(guest(client))).status_code == 422


def test_block_list_shows_only_my_blocks(client):
    a, b = guest(client, "A"), guest(client, "B")
    assert block(client, a, b["user_id"]).status_code == 201
    assert [x["user_id"] for x in client.get("/api/blocks", headers=auth(a)).json()] == [b["user_id"]]
    assert client.get("/api/blocks", headers=auth(b)).json() == []  # 나를 차단한 사람은 알려주지 않는다


# --- 목록·상세에서 숨김 --------------------------------------------------------------

def test_blocked_host_posts_hidden_from_me_only(client, make_post):
    pid = make_post(capacity=4)
    me, other = guest(client, "나"), guest(client, "다른사람")
    assert pid in visible_ids(client, me)

    block(client, me, host_of(client, pid))
    assert pid not in visible_ids(client, me)
    assert client.get(f"/api/posts/{pid}", headers=auth(me)).status_code == 404  # 없는 글과 같은 응답
    assert pid in visible_ids(client, other)   # 다른 사람에게는 그대로 보인다
    assert pid in visible_ids(client)          # 토큰 없이 봐도 그대로

    client.delete(f"/api/blocks/{host_of(client, pid)}", headers=auth(me))
    assert pid in visible_ids(client, me)


def test_host_who_blocked_me_is_hidden_too(client, make_post):
    """양방향: 상대가 나를 차단해도 상대의 글이 내게 보이지 않는다."""
    host, me = guest(client, "호스트"), guest(client, "나")
    pid = make_post(capacity=4, host=host["user_id"])
    assert pid in visible_ids(client, me)
    block(client, host, me["user_id"])
    assert pid not in visible_ids(client, me)
    assert client.get(f"/api/posts/{pid}", headers=auth(me)).status_code == 404


# --- 참여 거부 ------------------------------------------------------------------------

def test_cannot_join_post_of_blocked_host(client, make_post):
    pid = make_post(capacity=4)
    me = guest(client)
    block(client, me, host_of(client, pid))
    r = client.post(f"/api/posts/{pid}/join", headers=auth(me))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_allowed"


@pytest.mark.parametrize("direction", ["i_blocked", "blocked_me"])
def test_cannot_join_when_a_participant_is_blocked(client, make_post, direction):
    """호스트가 아니라 이미 참여한 다른 사람과 차단 관계여도 참여할 수 없다. 이유는 알려주지 않는다."""
    me, member = guest(client, "나"), guest(client, "참여자")
    pid = make_post(capacity=4, members=[member["user_id"]], joined=2)
    if direction == "i_blocked":
        block(client, me, member["user_id"])
    else:
        block(client, member, me["user_id"])

    assert pid in visible_ids(client, me)  # 호스트와는 관계가 없으므로 글은 보인다
    r = client.post(f"/api/posts/{pid}/join", headers=auth(me))
    assert r.status_code == 403 and r.json()["detail"] == {
        "code": "not_allowed", "message": "이 모집글에는 참여할 수 없어요"}
    assert client.get(f"/api/posts/{pid}").json()["joined"] == 2


def test_unblock_allows_join_again(client, make_post):
    pid = make_post(capacity=4)
    me = guest(client)
    target = host_of(client, pid)
    block(client, me, target)
    client.delete(f"/api/blocks/{target}", headers=auth(me))
    assert client.post(f"/api/posts/{pid}/join", headers=auth(me)).status_code == 200
