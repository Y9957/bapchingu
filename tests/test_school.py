"""학교 구글 계정 확인. 구글 대신 테스트용 RSA 키로 서명한 토큰을 실제 검사 코드에 넣는다."""
import time
from concurrent.futures import ThreadPoolExecutor

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from api import school
from api.main import create_app
from scripts import init_db
from test_deploy import empty_db  # noqa: F401

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CID = "test-client.apps.googleusercontent.com"


class Keys:
    error = None

    def get_signing_key_from_jwt(self, token):
        if self.error:
            raise self.error
        jwt.get_unverified_header(token)
        return type("K", (), {"key": KEY.public_key()})


@pytest.fixture
def keys():
    return Keys()


@pytest.fixture
def app_client(db_url, conn, keys):
    with TestClient(create_app(db_url, google=school.GoogleVerifier(CID, keys))) as c:
        yield c
    conn.rollback()
    conn.execute("DELETE FROM posts WHERE title = '인증 글'")
    conn.execute("DELETE FROM users WHERE nickname LIKE '학교%'")
    conn.commit()


def guest(c, name="학교1", **kw):
    return c.post("/api/guests", json={"nickname": name, **kw}).json()


def auth(g):
    return {"Authorization": "Bearer " + g["token"]}


def cred(g, sub="1001", key=KEY, alg="RS256", drop=(), **over):
    claims = {"iss": "https://accounts.google.com", "aud": CID, "sub": sub, "iat": int(time.time()),
              "exp": int(time.time()) + 600, "nonce": school.nonce_for(g["token"]),
              "hd": "kyungsung.ac.kr", "email": "a@kyungsung.ac.kr", "email_verified": True, **over}
    return jwt.encode({k: v for k, v in claims.items() if k not in drop}, key, algorithm=alg)


def verify(c, g, credential, **kw):
    return c.post("/api/me/verify", json={"credential": credential, **kw}, headers=auth(g))


@pytest.mark.parametrize("hd,name", [("kyungsung.ac.kr", "경성대"), ("pukyong.ac.kr", "부경대")])
def test_school_comes_from_google_not_from_the_screen(app_client, conn, hd, name):
    g = guest(app_client, school="경성대")
    r = verify(app_client, g, cred(g, sub="s-" + hd, hd=hd))
    assert r.status_code == 200 and (r.json()["school"], r.json()["verified"]) == (name, True)
    row = conn.execute("SELECT email, verified_hash FROM users WHERE id = %s", [g["user_id"]]).fetchone()
    assert row[0] is None and len(row[1]) == 64 and "s-" not in row[1]


@pytest.mark.parametrize("over", [
    {"aud": "someone-else"}, {"iss": "https://evil.example"}, {"exp": 1}, {"nonce": "x"},
    {"drop": ("nonce",)}, {"drop": ("exp",)}, {"key": OTHER},
])
def test_bad_tokens_are_refused(app_client, over):
    g = guest(app_client)
    r = verify(app_client, g, cred(g, **over))
    assert (r.status_code, r.json()["detail"]["code"]) == (401, "invalid_credential")
    assert app_client.get("/api/me", headers=auth(g)).json()["verified"] is False


def test_unsigned_and_garbage_tokens_are_refused(app_client):
    g = guest(app_client)
    for c in (cred(g, key="a" * 32, alg="HS256"), cred(g, key=None, alg="none"), "not-a-token"):
        assert verify(app_client, g, c).status_code == 401


@pytest.mark.parametrize("over", [
    {"drop": ("hd",)}, {"hd": "gmail.com"}, {"hd": "kyungsung.ac.kr.evil.com"}, {"hd": "pknu.ac.kr"}, {"hd": "ks.ac.kr"},
    {"email_verified": False}, {"drop": ("email_verified",)},
])
def test_only_school_accounts(app_client, over):
    g = guest(app_client)
    r = verify(app_client, g, cred(g, **over))
    assert (r.status_code, r.json()["detail"]["code"]) == (403, "not_school_account")


def test_someone_elses_credential_cannot_be_used(app_client):
    victim, thief = guest(app_client, "학교피해"), guest(app_client, "학교도둑")
    assert verify(app_client, thief, cred(victim)).status_code == 401


def test_one_account_verifies_one_person_and_can_switch_back(app_client, conn):
    a, b = guest(app_client, "학교A"), guest(app_client, "학교B")
    assert verify(app_client, a, cred(a)).status_code == 200
    r = verify(app_client, b, cred(b))
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "account_in_use")
    assert app_client.get("/api/me", headers=auth(b)).json()["user_id"] == b["user_id"]
    r = verify(app_client, b, cred(b), switch=True)
    assert r.status_code == 200 and r.json()["user_id"] == a["user_id"]
    for g in (a, b):   # 두 브라우저가 같은 사람이 된다
        assert app_client.get("/api/me", headers=auth(g)).json()["user_id"] == a["user_id"]
    conn.rollback()
    assert conn.execute("SELECT verified_at FROM users WHERE id = %s", [b["user_id"]]).fetchone()[0] is None


def test_same_account_again_is_fine_but_another_account_is_not(app_client):
    g = guest(app_client)
    assert verify(app_client, g, cred(g)).status_code == 200
    assert verify(app_client, g, cred(g)).status_code == 200
    r = verify(app_client, g, cred(g, sub="2002"))
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "already_verified")
    # 이미 인증한 사람은 다른 인증된 사람으로도 바꿀 수 없다
    other = guest(app_client, "학교C")
    verify(app_client, other, cred(other, sub="3003"))
    r = verify(app_client, g, cred(g, sub="3003"), switch=True)
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "already_verified")


def test_concurrent_verification_gives_one_winner(app_client):
    gs = [guest(app_client, f"학교동시{i}") for i in range(6)]
    with ThreadPoolExecutor(6) as ex:
        codes = list(ex.map(lambda g: verify(app_client, g, cred(g, sub="race")).status_code, gs))
    assert sorted(codes) == [200] + [409] * 5


def test_school_cannot_be_changed_after_verification(app_client):
    g = guest(app_client, school="부경대")
    put = lambda s: app_client.put("/api/me", json={"nickname": "학교1", "school": s}, headers=auth(g)).json()["school"]  # noqa: E731
    assert put("경성대") == "경성대"
    verify(app_client, g, cred(g, hd="pukyong.ac.kr"))
    assert put("경성대") == "부경대" and put(None) == "부경대"


def test_posts_show_verified_host(app_client):
    g = guest(app_client)
    from datetime import datetime, timedelta, timezone
    pid = app_client.post("/api/posts", headers=auth(g), json={
        "title": "인증 글", "place": "정문", "capacity": 2,
        "meet_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}).json()["id"]
    assert app_client.get(f"/api/posts/{pid}").json()["host"]["verified"] is False
    verify(app_client, g, cred(g))
    assert app_client.get(f"/api/posts/{pid}").json()["host"]["verified"] is True
    app_client.delete(f"/api/posts/{pid}", headers=auth(g))


def test_needs_login_and_configuration(app_client, client):
    g = guest(app_client)
    assert app_client.post("/api/me/verify", json={"credential": cred(g)}).status_code == 401
    assert app_client.get("/api/verify/config").json() == {"google_client_id": CID}
    assert client.get("/api/verify/config").json() == {"google_client_id": None}
    r = verify(client, g, cred(g))
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "not_configured")


def test_google_key_outage_is_not_reported_as_a_bad_account(app_client, keys):
    g = guest(app_client)
    keys.error = jwt.PyJWKClientConnectionError("down")
    r = verify(app_client, g, cred(g))
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "google_unavailable")


def test_existing_db_gets_the_new_column_without_losing_data(empty_db):  # noqa: F811
    init_db.init(empty_db)
    with psycopg.connect(empty_db) as c:
        c.execute("INSERT INTO users (nickname) VALUES ('실사용자')")
        c.execute("ALTER TABLE users DROP COLUMN verified_hash")
    for _ in range(2):
        assert init_db.init(empty_db) is False
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT count(*) FROM users WHERE nickname = '실사용자' AND verified_hash IS NULL").fetchone()[0] == 1
        c.execute("UPDATE users SET verified_hash = 'h' WHERE nickname = '실사용자'")
        with pytest.raises(psycopg.errors.UniqueViolation):
            c.execute("INSERT INTO users (nickname, verified_hash) VALUES ('둘째', 'h')")
