"""가상 방문자로 실제 API를 호출해 이벤트를 쌓는다. 분석 도구(analysis.report)를 검증하기 위한 것이다.

사용법:
    python scripts/simulate_usage.py --reset              # bapchingu_sim DB를 새로 만들고 40명 시뮬레이션
    python scripts/simulate_usage.py --reset --visitors 100 --seed 3
    $env:DATABASE_URL = "postgresql://bap:bap@localhost:5432/bapchingu_sim"; python -m analysis.report

주의:
    - 아래 PROB의 확률은 지어낸 가정이다. 이 스크립트가 만든 숫자는 사용자 행동의 근거가 아니며,
      리포트가 숫자를 맞게 세는지 확인하는 데만 쓴다.
    - 이름이 _sim으로 끝나는 DB에서만 돈다. 개발 DB(bapchingu)나 테스트 DB에 섞이지 않게 하기 위해서다.
    - 식사 완료는 약속 시각이 지나야 가능하다. 시뮬레이션에서는 확정된 약속의 시각을 DB에서 직접 2시간 전으로
      옮긴다 (시간 여행). 평가하려면 인증도 필요해서 가상 사용자를 DB에서 인증 처리한다. 이 둘만 API를 거치지 않는다.
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import uuid
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import load_seed  # noqa: E402
from api.main import create_app  # noqa: E402

DEFAULT_URL = "postgresql://bap:bap@localhost:5432/bapchingu_sim"

# 지어낸 가정 (실제 사용자 데이터에서 나온 값이 아님)
PROB = {
    "filter": 0.4,        # 필터를 한 번 바꿔 본다
    "restaurants": 0.3,   # 맛집 탭을 본다
    "view": 0.8,          # 모집글 상세를 하나 이상 본다
    "join": 0.5,          # 상세를 본 사람 중 참여를 시도한다
    "deposit": 0.7,       # 참여한 사람 중 예약금을 예치한다
    "confirm": 0.8,       # 모두 예치된 약속을 참여자가 확정한다
    "complete": 0.7,      # 확정된 약속의 식사 완료를 누른다
    "rate": 0.6,          # 함께 먹은 사람을 평가한다
}
SCORE_WEIGHTS = {"good": 0.7, "normal": 0.2, "bad": 0.1}
FILTERS = ["공강 일치", "오늘", "점심", "저녁", "그룹", "1:1"]
POPULAR = 8  # 방문자들이 주로 보는 앞쪽 모집글 수 (정원 마감 실패가 생기도록 몰리게)


def check_sim_url(url: str) -> str:
    dbname = psycopg.conninfo.conninfo_to_dict(url).get("dbname", "")
    if not dbname.endswith("_sim"):
        raise SystemExit(f"시뮬레이션은 이름이 _sim으로 끝나는 DB에서만 돌립니다 (지금: {dbname!r})")
    return dbname


def reset(url: str) -> None:
    info = psycopg.conninfo.conninfo_to_dict(url)
    dbname = info.pop("dbname")
    with psycopg.connect(psycopg.conninfo.make_conninfo(**info, dbname="postgres"), autocommit=True) as c:
        c.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    with psycopg.connect(url) as c:
        c.execute((ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))
        c.commit()
        # 내일 기준으로 적재해야 실행 시각과 상관없이 모든 데모 글이 앞으로의 약속이 된다
        load_seed.load(c, datetime.now(ZoneInfo("Asia/Seoul")).date() + timedelta(days=1))


class Visitor:
    def __init__(self, client, rnd: random.Random, n: int):
        self.client, self.rnd, self.n = client, rnd, n
        self.vid = str(uuid.uuid4())
        self.guest: dict | None = None
        self.queue: list[dict] = []

    def headers(self) -> dict:
        h = {"X-Visitor-Id": self.vid}
        if self.guest:
            h["Authorization"] = f"Bearer {self.guest['token']}"
        return h

    def track(self, name, post_id=None, **props):
        e = {"name": name}
        if post_id:
            e["post_id"] = post_id
        if props:
            e["props"] = props
        self.queue.append(e)

    def flush(self):
        while self.queue:
            batch, self.queue = self.queue[:20], self.queue[20:]
            r = self.client.post("/api/events", json={"visitor_id": self.vid, "events": batch},
                                 headers=self.headers())
            assert r.status_code == 202, r.text

    def get(self, path):
        return self.client.get(path, headers=self.headers())

    def post(self, path, body=None):
        return self.client.post(path, json=body, headers=self.headers())


def browse(v: Visitor) -> int | None:
    """앱 열기 -> (필터, 맛집 탭) -> 상세 보기. 참여하려고 마음먹은 글 id를 돌려준다."""
    rnd = v.rnd
    v.track("app_opened")
    v.track("tab_viewed", tab="find")
    if rnd.random() < PROB["filter"]:
        v.track("filter_changed", filter=rnd.choice(FILTERS))
    if rnd.random() < PROB["restaurants"]:
        v.track("tab_viewed", tab="restaurants")
        v.get("/api/restaurants")
    posts = [p for p in v.get("/api/posts").json() if p["status"] == "open"][:POPULAR]
    if not posts or rnd.random() >= PROB["view"]:
        v.flush()
        return None
    viewed = rnd.sample(posts, k=min(len(posts), rnd.randint(1, 3)))
    for p in viewed:
        v.get(f"/api/posts/{p['id']}")
        v.track("post_viewed", p["id"], **{"from": "find"})
    v.flush()
    if rnd.random() >= PROB["join"]:
        return None
    return rnd.choice(viewed)["id"]


def join(v: Visitor, target: int, stats: Counter) -> bool:
    """참여 시도 -> 예치. 목록을 본 뒤 다른 사람이 먼저 참여해 정원이 찼으면 실패한다."""
    rnd = v.rnd
    if v.guest is None:
        r = v.post("/api/guests", {"nickname": f"시뮬{v.n}"})
        assert r.status_code == 201, r.text
        v.guest = r.json()
    r = v.post(f"/api/posts/{target}/join")
    if r.status_code != 200:
        code = r.json().get("detail", {}).get("code") if r.headers.get("content-type", "").startswith("application/json") else None
        v.track("join_failed", target, code=code or str(r.status_code))
        v.flush()
        stats["join_failed"] += 1
        return False
    stats["joined"] += 1
    if rnd.random() < PROB["deposit"]:
        assert v.post(f"/api/posts/{target}/deposit").status_code in (200, 201)
        stats["deposited"] += 1
    return True


def simulate(url: str, visitors: int, seed: int) -> Counter:
    from fastapi.testclient import TestClient

    check_sim_url(url)
    rnd = random.Random(seed)
    stats: Counter = Counter()
    with TestClient(create_app(url)) as client:
        people = [Visitor(client, random.Random(rnd.random()), i + 1) for i in range(visitors)]
        joined: dict[int, list[Visitor]] = {}
        # 모두 먼저 목록을 보고, 그다음 섞인 순서로 참여한다. 그래서 본 뒤에 마감되는 글이 생긴다.
        intents = [(v, pid) for v in people if (pid := browse(v))]
        rnd.shuffle(intents)
        for v, pid in intents:
            if join(v, pid, stats):
                joined.setdefault(pid, []).append(v)

        # 확정: 모두 예치한 약속만 성공한다 (아니면 409 waiting_deposits)
        confirmed = []
        for pid, members in joined.items():
            if rnd.random() < PROB["confirm"]:
                r = members[0].post(f"/api/posts/{pid}/confirm")
                if r.status_code == 200:
                    confirmed.append(pid)
                    stats["confirmed_posts"] += 1
                else:
                    stats["confirm_blocked"] += 1

        # 시간 여행: 확정된 약속을 2시간 전으로 옮겨 식사 완료를 누를 수 있게 한다 (_sim DB에서만)
        if confirmed:
            with psycopg.connect(url) as c:
                c.execute("UPDATE posts SET meet_at = now() - interval '2 hours' WHERE id = ANY(%s)", [confirmed])
                # 평가는 인증한 사람만 할 수 있는데 인증 API가 아직 없어, 시뮬레이션 사용자를 DB에서 인증 처리한다
                c.execute("UPDATE users SET verified_at = now() WHERE NOT is_demo")

        for pid in confirmed:
            members = joined[pid]
            if rnd.random() >= PROB["complete"]:
                continue
            assert members[0].post(f"/api/posts/{pid}/complete").status_code == 200
            stats["completed_posts"] += 1
            for v in members:
                meal = next(m for m in v.get("/api/me/meals").json() if m["post"]["id"] == pid)
                for m in meal["members"]:
                    if rnd.random() < PROB["rate"]:
                        score = rnd.choices(list(SCORE_WEIGHTS), weights=SCORE_WEIGHTS.values())[0]
                        r = v.post(f"/api/posts/{pid}/ratings", {"ratee_id": m["user_id"], "score": score})
                        assert r.status_code == 201, r.text
                        stats["ratings"] += 1
    stats["visitors"] = visitors
    return stats


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="가상 방문자 시뮬레이션 (분석 도구 검증용)")
    ap.add_argument("--visitors", type=int, default=40)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--reset", action="store_true", help="_sim DB를 지우고 스키마·시드부터 다시 만든다")
    args = ap.parse_args(argv)
    url = os.environ.get("SIM_DATABASE_URL", DEFAULT_URL)
    dbname = check_sim_url(url)
    if args.reset:
        reset(url)
    stats = simulate(url, args.visitors, args.seed)
    print(f"[{dbname}] " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    print("이 숫자는 지어낸 확률에서 나온 것입니다. 리포트 검증용으로만 쓰세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
