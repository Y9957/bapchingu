"""쓰기 요청은 응답을 보내기 전에 커밋돼 있어야 한다.

브라우저에서 '게스트 생성 201 -> 바로 그 토큰으로 요청 -> 401'이 실제로 일어났다.
FastAPI의 yield 의존성(get_conn)은 기본적으로 응답을 보낸 '뒤에' 정리 코드(커밋)를 실행한다.
그래서 클라이언트가 성공 응답을 받은 순간에 아직 DB에 반영되지 않았을 수 있다.

이 경쟁 구간은 아주 짧아서 그냥 반복해서는 가끔만 재현된다 (실제로 4번 중 1번).
그래서 연결을 돌려줄 때(정리 단계) 0.3초를 기다리게 만든 서버로 테스트한다.
엔드포인트가 응답 전에 직접 커밋하지 않으면 다음 요청이 항상 반영 전 상태를 보게 되어
매번 실패하고, 직접 커밋하면 항상 통과한다.
TestClient는 요청 처리가 완전히 끝난 뒤 다음 요청을 보내므로 이 문제를 잡지 못한다.
"""
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn

from conftest import create_app

TEARDOWN_DELAY = 0.3
ROUNDS = 3


class SlowTeardownPool:
    """진짜 풀을 감싸서, 연결을 돌려주기(커밋/롤백) 전에 잠깐 기다린다."""

    def __init__(self, pool):
        self._pool = pool

    @contextmanager
    def connection(self, *args, **kwargs):
        with self._pool.connection(*args, **kwargs) as conn:
            yield conn
            time.sleep(TEARDOWN_DELAY)

    def close(self):
        self._pool.close()


@pytest.fixture(scope="module")
def slow_server(db_url):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = create_app(db_url)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    app.state.pool = SlowTeardownPool(app.state.pool)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


def test_guest_token_usable_immediately(slow_server):
    with httpx.Client(base_url=slow_server) as c:
        for i in range(ROUNDS):
            g = c.post("/api/guests", json={"nickname": f"즉시{i}"}).json()
            r = c.get("/api/blocks", headers={"Authorization": f"Bearer {g['token']}"})
            assert r.status_code == 200, f"게스트 생성 직후 그 토큰이 {r.status_code}"


def test_join_visible_immediately(slow_server, make_post):
    with httpx.Client(base_url=slow_server) as c:
        for i in range(ROUNDS):
            pid = make_post(capacity=4)
            g = c.post("/api/guests", json={"nickname": f"참여{i}"}).json()
            h = {"Authorization": f"Bearer {g['token']}"}
            assert c.post(f"/api/posts/{pid}/join", headers=h).status_code == 200
            p = c.get(f"/api/posts/{pid}", headers=h).json()
            assert (p["joined"], p["joined_by_me"]) == (2, True), "참여 직후 조회에 반영 안 됨"


def test_block_and_unblock_visible_immediately(slow_server, make_post):
    with httpx.Client(base_url=slow_server) as c:
        for i in range(ROUNDS):
            pid = make_post(capacity=4)
            host = c.get(f"/api/posts/{pid}").json()["host"]["id"]
            g = c.post("/api/guests", json={"nickname": f"차단{i}"}).json()
            h = {"Authorization": f"Bearer {g['token']}"}
            assert c.post("/api/blocks", json={"user_id": host}, headers=h).status_code == 201
            assert c.get(f"/api/posts/{pid}", headers=h).status_code == 404, "차단 직후에도 보임"
            assert c.delete(f"/api/blocks/{host}", headers=h).status_code == 204
            assert c.get(f"/api/posts/{pid}", headers=h).status_code == 200, "해제 직후에도 숨겨짐"


def test_complete_and_rating_visible_immediately(slow_server, make_post, confirm_in_db):
    with httpx.Client(base_url=slow_server) as c:
        for i in range(ROUNDS):
            a = c.post("/api/guests", json={"nickname": f"평가{i}"}).json()
            h = {"Authorization": f"Bearer {a['token']}"}
            pid = make_post(capacity=4, members=[a["user_id"]], joined=2, hours_from_now=-1)
            confirm_in_db(pid)
            host = c.get(f"/api/posts/{pid}").json()["host"]["id"]
            assert c.post(f"/api/posts/{pid}/complete", headers=h).status_code == 200
            # 완료 응답 직후 평가: 완료가 아직 반영 안 됐으면 409 not_completed
            r = c.post(f"/api/posts/{pid}/ratings", json={"ratee_id": host, "score": "good"}, headers=h)
            assert r.status_code == 201, f"완료 직후 평가가 {r.status_code}"
            meal = next(m for m in c.get("/api/me/meals", headers=h).json() if m["post"]["id"] == pid)
            assert meal["members"][0]["my_score"] == "good", "평가 직후 조회에 반영 안 됨"


def test_deposit_and_confirm_visible_immediately(slow_server, make_post):
    with httpx.Client(base_url=slow_server) as c:
        for i in range(ROUNDS):
            a = c.post("/api/guests", json={"nickname": f"예치{i}"}).json()
            h = {"Authorization": f"Bearer {a['token']}"}
            pid = make_post(capacity=4, host=a["user_id"], joined=1)
            other = c.post("/api/guests", json={"nickname": f"상대{i}"}).json()
            ho = {"Authorization": f"Bearer {other['token']}"}
            assert c.post(f"/api/posts/{pid}/join", headers=ho).status_code == 200
            assert c.post(f"/api/posts/{pid}/deposit", headers=h).status_code == 201
            # 예치 응답 직후 상대가 예치하고 바로 확정: 앞의 예치가 반영 안 됐으면 waiting_deposits
            assert c.post(f"/api/posts/{pid}/deposit", headers=ho).status_code == 201
            r = c.post(f"/api/posts/{pid}/confirm", headers=ho)
            assert r.status_code == 200, f"예치 직후 확정이 {r.status_code} {r.text}"
            # 확정 응답 직후 다른 사람의 참여는 막혀야 한다
            late = c.post("/api/guests", json={"nickname": f"늦음{i}"}).json()
            r = c.post(f"/api/posts/{pid}/join", headers={"Authorization": f"Bearer {late['token']}"})
            assert r.status_code == 409, "확정 직후에도 참여가 됨"
