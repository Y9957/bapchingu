"""'한 번만' 규칙과 데이터 품질 규칙이 앱 코드가 아니라 DB 제약으로 막히는지 확인한다."""
import psycopg
import pytest


def _one(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


@pytest.fixture
def tx(conn):
    """각 테스트를 트랜잭션 안에서 실행하고 끝나면 되돌린다."""
    yield conn
    conn.rollback()


def test_duplicate_participant_rejected(tx):
    post_id, user_id = _one(tx, "SELECT post_id, user_id FROM participants LIMIT 1")
    with pytest.raises(psycopg.errors.UniqueViolation):
        tx.execute("INSERT INTO participants (post_id, user_id) VALUES (%s, %s)", [post_id, user_id])


def test_one_to_one_with_capacity_3_rejected(tx):
    host = _one(tx, "SELECT id FROM users LIMIT 1")[0]
    with pytest.raises(psycopg.errors.CheckViolation):
        tx.execute(
            """INSERT INTO posts (host_id, title, meet_at, capacity, match_type)
               VALUES (%s, '1:1인데 3명', now() + interval '1 day', 3, 'one_to_one')""",
            [host],
        )


def test_zero_price_rejected(tx):
    with pytest.raises(psycopg.errors.CheckViolation):
        tx.execute("INSERT INTO restaurants (name, area, category, price_krw) VALUES ('0원집', '테스트', '한식', 0)")


def test_self_block_rejected(tx):
    user = _one(tx, "SELECT id FROM users LIMIT 1")[0]
    with pytest.raises(psycopg.errors.CheckViolation):
        tx.execute("INSERT INTO blocks (user_id, blocked_id) VALUES (%s, %s)", [user, user])


def test_duplicate_vote_rejected(tx):
    rid = _one(tx, "SELECT id FROM restaurants LIMIT 1")[0]
    uid = _one(tx, "SELECT id FROM users LIMIT 1")[0]
    tx.execute("INSERT INTO restaurant_votes (restaurant_id, user_id) VALUES (%s, %s)", [rid, uid])
    with pytest.raises(psycopg.errors.UniqueViolation):
        tx.execute("INSERT INTO restaurant_votes (restaurant_id, user_id) VALUES (%s, %s)", [rid, uid])


def test_participant_over_capacity_rejected_by_db(tx):
    """앱 코드를 거치지 않고 DB에 직접 넣어도 정원을 넘을 수 없다 (participants_capacity 트리거)."""
    post_id = _one(tx, "SELECT id FROM post_summary WHERE joined = capacity LIMIT 1")[0]
    user = _one(tx, """SELECT id FROM users u WHERE NOT EXISTS
                       (SELECT 1 FROM participants p WHERE p.post_id = %s AND p.user_id = u.id) LIMIT 1""",
                [post_id])[0]
    with pytest.raises(psycopg.errors.CheckViolation) as e:
        tx.execute("INSERT INTO participants (post_id, user_id) VALUES (%s, %s)", [post_id, user])
    assert e.value.diag.constraint_name == "participants_capacity"


def test_load_seed_is_idempotent(db_url):
    """적재를 한 번 더 돌려도 건수가 같아야 한다."""
    from conftest import BASE_DATE
    import load_seed

    count = "SELECT (SELECT count(*) FROM posts), (SELECT count(*) FROM participants), " \
            "(SELECT count(*) FROM restaurants), (SELECT count(*) FROM users WHERE is_demo), "             "(SELECT count(*) FROM deposits d JOIN users u ON u.id = d.user_id WHERE u.is_demo)"
    with psycopg.connect(db_url) as c:
        before = c.execute(count).fetchone()
        load_seed.load(c, BASE_DATE)
        after = c.execute(count).fetchone()
    # 데모 참여자 165명분 예약금도 예치 상태로 들어가고, 다시 적재해도 중복되지 않는다
    assert before == after == (80, 165, 43, 89, 165)
