"""공개 배포 준비: 요청 제한, DB 보호, 자동 준비, 오래된 기록 삭제."""
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

import load_seed
from api import limits
from api.main import create_app
from conftest import ROOT, TEST_URL
from scripts import init_db

INFO = psycopg.conninfo.conninfo_to_dict(TEST_URL)
URL = psycopg.conninfo.make_conninfo(**{**INFO, "dbname": "bapchingu_deploy_test"})


def admin():
    return psycopg.connect(psycopg.conninfo.make_conninfo(**{**INFO, "dbname": "postgres"}), autocommit=True)


@pytest.fixture
def empty_db():
    name = sql.Identifier("bapchingu_deploy_test")
    with admin() as c:
        c.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
        c.execute(sql.SQL("CREATE DATABASE {}").format(name))
    yield URL
    with admin() as c:
        c.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))


# --- 요청 제한 ---------------------------------------------------------------------------

class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def test_limit_per_ip_and_window():
    clock = Clock()
    lim = limits.Limiter(clock)
    window, per_ip, _ = limits.RULES["guest"]
    assert all(lim.allow("guest", "1.1.1.1") for _ in range(per_ip))
    assert not lim.allow("guest", "1.1.1.1")
    assert lim.allow("guest", "2.2.2.2")          # 다른 주소는 영향 없음
    assert lim.allow("write", "1.1.1.1")          # 다른 종류도 따로 센다
    clock.t += window
    assert lim.allow("guest", "1.1.1.1")


def test_total_limit_holds_even_if_ip_is_faked():
    lim = limits.Limiter(Clock())
    total = limits.RULES["guest"][2]
    assert sum(lim.allow("guest", f"fake-{i}") for i in range(total * 2)) == total


def test_memory_is_bounded_but_total_limit_survives(monkeypatch):
    monkeypatch.setattr(limits, "MAX_KEYS", 50)
    lim = limits.Limiter(Clock())
    n = sum(lim.allow("event", f"fake-{i}") for i in range(2000))
    assert n == limits.RULES["event"][2] and len(lim.hits) <= 60


@pytest.mark.parametrize("method,path,rule", [
    ("GET", "/api/posts", None), ("POST", "/api/guests", "guest"), ("POST", "/api/guests/", "guest"),
    ("POST", "/api/events", "event"), ("DELETE", "/api/posts/1", "write"), ("PUT", "/api/me", "write"), ("POST", "/x", None),
])
def test_rule_for(method, path, rule):
    assert limits.rule_for(method, path) == rule


@pytest.fixture
def limited(db_url):
    with TestClient(create_app(db_url, rate_limit=True)) as c:
        yield c


def test_guest_creation_is_limited_and_reading_is_not(limited, conn):
    n = limits.RULES["guest"][1]
    codes = [limited.post("/api/guests", json={"nickname": "제한시험"}).status_code for _ in range(n + 3)]
    assert codes == [201] * n + [429] * 3
    assert limited.post("/api/guests", json={"nickname": "x"}).json()["detail"]["code"] == "rate_limited"
    assert all(limited.get("/api/posts").status_code == 200 for _ in range(5))
    conn.rollback()
    conn.execute("DELETE FROM users WHERE nickname = '제한시험'")
    conn.commit()


def test_edge_address_wins_over_faked_forwarded_for(limited):
    def hit(i, edge):
        return limited.post("/api/feedback", json={}, headers={"X-Forwarded-For": f"9.9.9.{i}", "CF-Connecting-IP": edge}).status_code
    n = limits.RULES["write"][1]
    assert 429 not in {hit(i, "1.1.1.1") for i in range(n)}
    assert hit(200, "1.1.1.1") == 429 and hit(200, "2.2.2.2") != 429


def test_large_or_unknown_length_body_is_refused(limited):
    assert limited.post("/api/feedback", content=b"x" * (limits.MAX_BODY + 1)).status_code == 413
    assert limited.post("/api/feedback", content=iter([b"{}"])).status_code == 411


def test_limits_are_off_by_default(db_url, conn):
    with TestClient(create_app(db_url)) as c:
        codes = {c.post("/api/guests", json={"nickname": "제한없음"}).status_code for _ in range(limits.RULES["guest"][1] + 5)}
    assert codes == {201}
    conn.rollback()
    conn.execute("DELETE FROM users WHERE nickname = '제한없음'")
    conn.commit()


# --- DB 보호와 자동 준비 -------------------------------------------------------------------

def test_init_creates_once_and_never_touches_existing_data(empty_db):
    assert init_db.init(empty_db) is True
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT (SELECT count(*) FROM posts), (SELECT count(*) FROM restaurants)").fetchone() == (80, 43)
        c.execute("INSERT INTO users (nickname) VALUES ('실사용자')")
        c.execute("DELETE FROM posts")
    assert init_db.init(empty_db) is False
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT (SELECT count(*) FROM posts), (SELECT count(*) FROM users WHERE NOT is_demo)").fetchone() == (0, 1)


def test_concurrent_init_runs_once(empty_db):
    with ThreadPoolExecutor(4) as ex:
        assert sorted(ex.map(lambda _: init_db.init(empty_db), range(4))) == [False] * 3 + [True]
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT count(*) FROM posts").fetchone()[0] == 80


def test_failed_init_leaves_an_empty_db_to_retry(empty_db, monkeypatch):
    monkeypatch.setattr(init_db, "load", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        init_db.init(empty_db)
    monkeypatch.setattr(init_db, "load", load_seed.load)
    assert init_db.init(empty_db) is True


def test_pooler_url_is_refused():
    with pytest.raises(SystemExit, match="연결 풀"):
        init_db.check_url("postgresql://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/db")


def test_schema_refuses_to_drop_real_users(empty_db):
    init_db.init(empty_db)
    schema = (ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(empty_db) as c:
        c.execute("INSERT INTO users (nickname) VALUES ('실사용자')")
    with psycopg.connect(empty_db) as c, pytest.raises(psycopg.errors.RaiseException, match="실제 사용자"):
        c.execute(schema)
    # psql -f 처럼 문장을 하나씩 보내고 오류가 나도 계속하는 경우에도 지워지지 않는다
    with psycopg.connect(empty_db, autocommit=True) as c:
        head = schema[:schema.index("CREATE EXTENSION")]
        guard, drops = head[:head.index("DROP TABLE")], head[head.index("DROP TABLE"):]
        begin, do = guard.split("DO $$", 1)
        for stmt in (begin, "DO $$" + do, *[d + ";" for d in drops.split(";") if d.strip()], "COMMIT"):
            try:
                c.execute(stmt)
            except psycopg.Error:
                pass
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT count(*) FROM users WHERE NOT is_demo").fetchone()[0] == 1
    # 명시적으로 허용하면 다시 만들 수 있다 (개발용)
    with psycopg.connect(empty_db) as c:
        c.execute("SET bap.allow_reset = 'on'")
        c.execute(schema)
        c.commit()
        assert c.execute("SELECT count(*) FROM users").fetchone()[0] == 0


def test_demo_posts_do_not_promise_chat(empty_db):
    init_db.init(empty_db)
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT count(*) FROM posts WHERE description LIKE '%채팅%'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM posts WHERE description = '메뉴는 만나서 함께 정해요.'").fetchone()[0] == 60


# --- 오래된 기록 삭제 -----------------------------------------------------------------------

def test_daily_refresh_deletes_old_events(empty_db):
    init_db.init(empty_db)
    with psycopg.connect(empty_db) as c:
        for days in (1, 89, 91, 400):
            c.execute("INSERT INTO events (occurred_at, source, name) VALUES (now() - make_interval(days => %s), 'client', 'app_opened')", [days])
    with TestClient(create_app(empty_db, demo_refresh=True)) as c:
        assert c.get("/api/posts").status_code == 200
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT count(*) FROM events").fetchone()[0] == 2
