"""빈 DB에만 테이블을 만들고 데모 데이터를 넣는다. 배포할 때 서버를 켜기 전에 매번 실행한다.

    DATABASE_URL=... python scripts/init_db.py

- users 테이블이 이미 있으면 아무것도 하지 않는다. 다시 배포해도 사용자 데이터는 그대로다.
- 테이블 구조가 바뀌는 배포는 여기서 처리하지 않는다. 그때는 ALTER 문을 따로 실행해야 한다.
"""
import os
import sys
from datetime import datetime
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.load_seed import KST, load  # noqa: E402


def check_url(url: str) -> None:
    host = psycopg.conninfo.conninfo_to_dict(url).get("host", "")
    if "-pooler" in host:
        # 연결 풀(pgbouncer)은 연결마다 정하는 시간대 설정을 지켜 주지 않는다
        raise SystemExit("Neon의 연결 풀 주소입니다. Connection pooling을 끈 직접 연결 주소를 쓰세요")


def init(url: str) -> bool:
    """새로 만들었으면 True, 이미 있으면 False."""
    check_url(url)
    with psycopg.connect(url, connect_timeout=30, autocommit=True) as lock:
        # 서버 두 개가 동시에 켜져도 한 번만 만든다 (연결이 끝나면 풀린다)
        lock.execute("SELECT pg_advisory_lock(hashtext('init_db'))")
        if lock.execute("SELECT to_regclass('public.users')").fetchone()[0] is not None:
            return False
        with psycopg.connect(url, connect_timeout=30) as conn:
            # 맨 끝의 COMMIT을 빼서 테이블과 데모 데이터를 한 트랜잭션으로 넣는다.
            # 데이터를 넣다가 실패하면 테이블도 남지 않아 다음에 처음부터 다시 만든다.
            schema, sep, rest = (ROOT / "db" / "schema.sql").read_text(encoding="utf-8").rpartition("COMMIT;")
            if not sep or rest.strip():
                raise RuntimeError("schema.sql은 COMMIT;으로 끝나야 합니다")
            conn.execute(schema)
            load(conn, datetime.now(KST).date())
        return True


if __name__ == "__main__":
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("DATABASE_URL이 없습니다")
    print("DB 준비 완료: " + ("새로 만들었습니다" if init(os.environ["DATABASE_URL"]) else "이미 있어 그대로 둡니다"))
