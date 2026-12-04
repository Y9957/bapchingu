"""테스트용 DB 준비.

실제 PostgreSQL(docker compose의 db 컨테이너)에 별도 데이터베이스 `bapchingu_test`를 만들고,
db/schema.sql과 scripts/load_seed.py로 1단계와 같은 방식으로 적재한 뒤 API를 호출한다.
개발용 DB(bapchingu)는 건드리지 않는다.

TEST_DATABASE_URL로 다른 DB를 지정할 수 있다 (예: CI의 postgres 서비스).
"""
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import load_seed  # noqa: E402
from api.main import create_app  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
TEST_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://bap:bap@localhost:5432/bapchingu_test")

# 기준일을 '내일'로 잡으면 '오늘' 데모 글도 전부 미래 시각이 되어, 실행 시각과 상관없이
# 80개 모두 '앞으로의 약속'이 된다. (테스트 결과가 실행 시간대에 따라 달라지지 않게)
BASE_DATE: date = datetime.now(KST).date() + timedelta(days=1)


def _recreate_database(url: str) -> None:
    info = psycopg.conninfo.conninfo_to_dict(url)
    dbname = info.pop("dbname")
    admin_url = psycopg.conninfo.make_conninfo(**info, dbname="postgres")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))


@pytest.fixture(scope="session")
def db_url() -> str:
    _recreate_database(TEST_URL)
    with psycopg.connect(TEST_URL) as conn:
        conn.execute((ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))
        conn.commit()
        load_seed.load(conn, BASE_DATE)
    return TEST_URL


@pytest.fixture(scope="session")
def client(db_url):
    with TestClient(create_app(db_url)) as c:
        yield c


@pytest.fixture
def conn(db_url):
    with psycopg.connect(db_url) as c:
        yield c


@pytest.fixture(scope="session")
def live_server(db_url):
    """실제 uvicorn 서버를 스레드로 띄운다. 동시 요청 테스트는 TestClient가 아니라 진짜 HTTP로 한다."""
    import socket
    import threading
    import time

    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(db_url), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "테스트 서버가 시작되지 않았습니다"
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def make_post(conn):
    """테스트 전용 모집글을 만든다 (호스트 1명 + 데모 참여자 joined-1명). 끝나면 지운다."""
    created = []

    def _make(capacity: int, joined: int = 1, status: str | None = None, hours_from_now: float = 24,
              host: str | None = None, members: list[str] | None = None):
        """host: 호스트 user_id (없으면 새 데모 사용자). members: 호스트 외 참여자 user_id 목록."""
        if host is None:
            host = conn.execute(
                "INSERT INTO users (nickname, is_demo) VALUES ('테스트호스트', true) RETURNING id"
            ).fetchone()[0]
        match_type = "one_to_one" if capacity == 2 else "group"
        pid = conn.execute(
            """INSERT INTO posts (host_id, title, meet_at, capacity, match_type)
               VALUES (%s, '테스트 모집글', now() + make_interval(secs => %s), %s, %s) RETURNING id""",
            [host, hours_from_now * 3600, capacity, match_type],
        ).fetchone()[0]
        extra = list(members or [])
        extra += [r[0] for r in conn.execute(
            "INSERT INTO users (nickname, is_demo) SELECT '테스트참여자', true FROM generate_series(1, %s) RETURNING id",
            [max(0, joined - 1 - len(extra))],
        ).fetchall()]
        members = [host] + extra
        for u in members:
            conn.execute("INSERT INTO participants (post_id, user_id) VALUES (%s, %s)", [pid, u])
        if status:
            conn.execute("UPDATE posts SET status = %s WHERE id = %s", [status, pid])
        conn.commit()
        created.append(pid)
        return pid

    yield _make
    conn.rollback()
    for pid in created:
        conn.execute("DELETE FROM posts WHERE id = %s", [pid])
    conn.execute("DELETE FROM users WHERE nickname IN ('테스트호스트', '테스트참여자')")
    conn.commit()


@pytest.fixture
def confirm_in_db(conn):
    """지난 약속을 '모두 예치하고 확정된' 상태로 만든다 (약속 전에 확정한 것과 같은 상태).

    예치·확정 API는 약속 시각 전에만 되므로, 이미 지난 약속을 테스트하려면 DB에 직접 상태를 만든다.
    """
    def _confirm(pid: int):
        conn.execute("INSERT INTO appointments (post_id, status, confirmed_at) VALUES (%s, 'confirmed', now())",
                     [pid])
        conn.execute("""INSERT INTO deposits (post_id, user_id, amount)
                        SELECT post_id, user_id, 3000 FROM participants WHERE post_id = %s""", [pid])
        conn.execute("UPDATE posts SET status = 'closed' WHERE id = %s", [pid])
        # 평가는 인증한 사람만 할 수 있다. 인증 API가 아직 없어 DB에 직접 넣는다.
        conn.execute("UPDATE users SET verified_at = now() WHERE id IN (SELECT user_id FROM participants WHERE post_id = %s)",
                     [pid])
        conn.commit()
    return _confirm
