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
