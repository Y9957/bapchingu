"""seed/*.csv를 PostgreSQL에 적재한다.

사용법:
    export DATABASE_URL=postgresql://bap:bap@localhost:5432/bapchingu
    python scripts/load_seed.py                     # 오늘 날짜 기준
    python scripts/load_seed.py --base-date 2026-12-01

설계 포인트:
    - 멱등성: 몇 번을 다시 돌려도 결과가 같다. 데모 데이터는 지우고 다시 넣고,
      맛집은 source_key 기준 upsert 한다.
    - 하나의 트랜잭션: 중간에 실패하면 아무것도 바뀌지 않는다.
    - 상대 날짜 변환: 앱의 '오늘', '내일', '목요일'을 base-date 기준 절대 시각으로 바꾼다.
      그래서 언제 적재해도 데모 모집글이 '앞으로의 약속'으로 보인다.
"""
import argparse
import csv
import json
import os
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

ROOT = Path(__file__).resolve().parent.parent
KST = ZoneInfo("Asia/Seoul")
WEEKDAYS = {"월요일": 1, "화요일": 2, "수요일": 3, "목요일": 4, "금요일": 5, "토요일": 6, "일요일": 7}

# 앱 코드의 riceBase와 같은 값: demoRiceBase가 없는 글은 id로 이 배열에서 고른다
APP_RICE_BASE = [54, 62, 49, 75, 58, 68, 53, 72, 56, 64, 59, 81, 50, 66, 73, 55, 61, 78, 57, 69]

# 테스트용 '나' (앱의 초기 프로필과 같은 공강: 월 12시, 화 13시, 수 12시)
ME = {"nickname": "새내기 복학생", "department": "경영학과", "slots": [(1, 12), (2, 13), (3, 12)]}
GUEST_POOL = 8  # 이미 참여한 인원을 채울 데모 참여자 수


def to_meet_at(label: str, hhmm: str, base: date) -> datetime:
    """'오늘'·'내일'·'목요일' + '12:30' -> base 기준 절대 시각 (KST)."""
    if label == "오늘":
        d = base
    elif label == "내일":
        d = base + timedelta(days=1)
    elif label in WEEKDAYS:
        ahead = (WEEKDAYS[label] - base.isoweekday()) % 7 or 7  # 다음에 오는 그 요일
        d = base + timedelta(days=ahead)
    else:
        raise ValueError(f"알 수 없는 날짜 표현: {label}")
    h, m = map(int, hhmm.split(":"))
    return datetime.combine(d, time(h, m), tzinfo=KST)


def split_dept(dept: str) -> tuple[str, int | None]:
    """'컴퓨터공학과 · 3학년' -> ('컴퓨터공학과', 3)"""
    name, _, grade = dept.partition(" · ")
    digits = "".join(ch for ch in grade if ch.isdigit())
    return name, int(digits) if digits else None


# 부경대 데모 사용자는 실제 학과 이름을 지어내지 않도록 계열로만 적는다
PKNU_DEPTS = ["공학 계열", "자연과학 계열", "인문 계열", "사회과학 계열"]


def demo_profile(p: dict) -> tuple[str, str, int | None]:
    """데모 호스트의 (학교, 학과, 학년). id가 짝수면 부경대, 홀수면 경성대."""
    dept, grade = split_dept(p["dept"])
    pid = int(p["id"])
    if pid % 2 == 0:
        return "부경대", PKNU_DEPTS[(pid // 2) % len(PKNU_DEPTS)], grade
    return "경성대", dept, grade


def demo_title(title: str) -> str:
    """제목 앞의 '오늘'·'내일'을 뗀다. 하루가 지나면 실제 날짜와 어긋나기 때문이다."""
    return re.sub(r"^(오늘|내일)\s+", "", title)


def demo_desc(desc: str) -> str:
    """프로토타입 글에 반복된 채팅 안내를 바꾼다. 채팅 기능이 없기 때문이다."""
    return re.sub(r"메뉴와 정확한 장소는 채팅에서 함께 정해요\.(\s*메뉴와 정확한 장소는 채팅에서 함께 정해요\.)*",
                  "메뉴는 만나서 함께 정해요.", desc)


def read_csv(name: str) -> list[dict]:
    with open(ROOT / "seed" / name, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load(conn: psycopg.Connection, base: date) -> None:
    posts = read_csv("posts.csv")
    restaurants = read_csv("restaurants.csv")

    with conn.cursor() as cur:
        # 1) 기존 데모 데이터 정리 (실제 사용자 데이터는 건드리지 않음)
        cur.execute("DELETE FROM posts WHERE host_id IN (SELECT id FROM users WHERE is_demo)")
        cur.execute("DELETE FROM users WHERE is_demo")

        # 2) 맛집: source_key 기준 upsert
        for r in restaurants:
            price = int(r["price"]) if r["price"] else None
            cur.execute(
                """
                INSERT INTO restaurants (source_key, name, area, category, menu, price_krw,
                                         price_verified, price_per_person, source_url, collected_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (source_key) DO UPDATE SET
                  name = EXCLUDED.name, area = EXCLUDED.area, category = EXCLUDED.category,
                  menu = EXCLUDED.menu, price_krw = EXCLUDED.price_krw,
                  price_verified = EXCLUDED.price_verified,
                  price_per_person = EXCLUDED.price_per_person, source_url = EXCLUDED.source_url,
                  collected_at = EXCLUDED.collected_at
                """,
                (r["id"], r["name"], r["area"], r["food"], r["menu"], price,
                 price is not None and r["priceVerified"] == "True",
                 price is not None and r["budgetEligible"] == "True",
                 r["source"] or None),
            )

        # 3) 테스트용 '나'와 공강
        cur.execute(
            """INSERT INTO users (nickname, emoji, department, is_demo, verified_at)
               VALUES (%s, '🙂', %s, true, now()) RETURNING id""",
            (ME["nickname"], ME["department"]),
        )
        me_id = cur.fetchone()[0]
        cur.executemany(
            "INSERT INTO free_slots (user_id, weekday, hour) VALUES (%s, %s, %s)",
            [(me_id, wd, hr) for wd, hr in ME["slots"]],
        )

        insert_demo_posts(cur, posts, base)

    conn.commit()


def insert_demo_posts(cur: psycopg.Cursor, posts: list[dict], base: date) -> None:
    # 4) 데모 참여자 풀
    guests = []
    for i in range(1, GUEST_POOL + 1):
        cur.execute(
            "INSERT INTO users (nickname, emoji, is_demo) VALUES (%s, '🙂', true) RETURNING id",
            (f"데모참여자{i}",),
        )
        guests.append(cur.fetchone()[0])

    # 5) 호스트, 모집글, 참여자
    for p in posts:
        school, dept, grade = demo_profile(p)
        pid = int(p["id"])
        bapkg = int(p["demoRiceBase"]) if p["demoRiceBase"] else APP_RICE_BASE[(pid - 1) % 20]
        cur.execute(
            """INSERT INTO users (nickname, school, emoji, department, grade, bapkg, is_demo)
               VALUES (%s, %s, %s, %s, %s, %s, true) RETURNING id""",
            (p["who"], school, p["emoji"], dept, grade, bapkg),
        )
        host_id = cur.fetchone()[0]

        capacity, joined = int(p["max"]), int(p["joined"])
        cur.execute(
            """INSERT INTO posts (host_id, title, description, place_text, meet_at, capacity,
                                  match_type, status, topics)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (host_id, demo_title(p["title"]), demo_desc(p["desc"]), p["place"], to_meet_at(p["date"], p["time"], base),
             capacity, "one_to_one" if capacity == 2 else "group",
             "full" if joined >= capacity else "open", json.loads(p["topics"])),
        )
        post_id = cur.fetchone()[0]

        # 호스트도 참여자 한 명이다. 나머지 인원은 데모 참여자로 채운다.
        members = [host_id] + guests[: max(0, joined - 1)]
        cur.executemany(
            "INSERT INTO participants (post_id, user_id) VALUES (%s, %s)",
            [(post_id, u) for u in members],
        )

        # 데모 참여자는 예약금을 이미 예치한 상태로 넣는다 (실제 결제 없음, 기록만).
        # 데모 사용자는 버튼을 누를 수 없으므로, 이렇게 해야 실제 사용자가 참여 -> 예치 -> 확정
        # 흐름을 혼자서 끝까지 시연할 수 있다.
        cur.execute("INSERT INTO appointments (post_id) VALUES (%s)", [post_id])
        cur.executemany(
            "INSERT INTO deposits (post_id, user_id, amount) VALUES (%s, %s, 3000)",
            [(post_id, u) for u in members],
        )


def refresh_demo(conn: psycopg.Connection, base: date) -> bool:
    """데모 모집글을 base 날짜 기준으로 새로 채운다. 이미 채운 날이면 아무것도 하지 않고 False.

    - 실제 사용자가 참여했거나 평가·차단한 데모 글과 사람은 남긴다.
    - 맛집은 건드리지 않는다 (사람이 검토해 바꾼 가격이 시드 값으로 돌아가지 않게).
    - 커밋은 호출하는 쪽이 한다.
    """
    posts = read_csv("posts.csv")
    with conn.cursor(row_factory=psycopg.rows.tuple_row) as cur:
        # 여러 요청이 동시에 와도 한 번만 갱신한다
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('refresh_demo'))")
        cur.execute("SELECT 1 FROM demo_state WHERE refreshed_on >= %s", [base])
        if cur.fetchone():
            return False
        cur.execute("""DELETE FROM posts p USING users h
                       WHERE h.id = p.host_id AND h.is_demo AND NOT EXISTS (
                         SELECT 1 FROM participants pa JOIN users u ON u.id = pa.user_id
                         WHERE pa.post_id = p.id AND NOT u.is_demo)""")
        cur.execute("""DELETE FROM users u WHERE u.is_demo
                         AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.host_id = u.id)
                         AND NOT EXISTS (SELECT 1 FROM participants pa WHERE pa.user_id = u.id)
                         AND NOT EXISTS (SELECT 1 FROM ratings r WHERE u.id IN (r.rater_id, r.ratee_id))
                         AND NOT EXISTS (SELECT 1 FROM blocks b WHERE u.id IN (b.user_id, b.blocked_id))""")
        insert_demo_posts(cur, posts, base)
        cur.execute("""INSERT INTO demo_state (refreshed_on) VALUES (%s)
                       ON CONFLICT (id) DO UPDATE SET refreshed_on = EXCLUDED.refreshed_on""", [base])
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-date", type=date.fromisoformat, default=datetime.now(KST).date(),
                    help="'오늘'로 취급할 날짜 (기본: 오늘)")
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL", "postgresql://bap:bap@localhost:5432/bapchingu")
    with psycopg.connect(url) as conn:
        load(conn, args.base_date)
        with conn.cursor() as cur:
            cur.execute("""SELECT (SELECT count(*) FROM posts), (SELECT count(*) FROM participants),
                                  (SELECT count(*) FROM restaurants), (SELECT count(*) FROM users)""")
            n_posts, n_part, n_rest, n_users = cur.fetchone()
    print(f"기준일 {args.base_date}: 모집글 {n_posts}개, 참여 {n_part}건, 맛집 {n_rest}곳, 사용자 {n_users}명 적재 완료")


if __name__ == "__main__":
    main()
