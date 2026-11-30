"""수집 결과를 restaurants 테이블에 반영한다.

규칙:
- 사람이 확인한 값(가격, 메뉴, 1인 가격 여부)은 수집이 절대 덮어쓰지 않는다.
- 새 장소는 status='suggested'로만 들어간다. 앱에는 검토(review)를 거쳐 active가 된 뒤에 보인다.
- 카카오 id가 없는 기존 맛집(시드)은 정규화한 이름이 정확히 한 곳과 같을 때만 연결한다.
  애매하면 연결하지 않고 새 후보로 올려, 검토 CSV에서 '중복일 수 있음'으로 보여준다.
- rejected로 뺀 곳은 다시 후보로 올라오지 않는다 (카카오 id로 기억).
- 폐업 판단은 하지 않는다. 연결된 활성 맛집이 이번 검색에 없으면 '없어짐'으로 세기만 한다.
함수는 커밋하지 않는다. 커밋·롤백은 호출하는 쪽(run_collection, 테스트)이 정한다.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field

import psycopg

from . import config
from .kakao import CollectResult, KakaoClient, Rect, collect
from .normalize import Place, core_name, norm_name, second_category, to_place


@dataclass
class Report:
    requests: int = 0
    fetched: int = 0
    inserted: int = 0
    linked: int = 0
    refreshed: int = 0
    skipped: Counter = field(default_factory=Counter)
    unmapped: Counter = field(default_factory=Counter)  # 분류 밖으로 건너뛴 곳의 카카오 분류별 수
    missing: list[tuple[int, str]] = field(default_factory=list)
    truncated: int = 0

    def summary(self) -> str:
        skipped = ", ".join(f"{k} {v}" for k, v in sorted(self.skipped.items())) or "없음"
        lines = [
            f"API 호출 {self.requests}회, 받은 장소 {self.fetched}곳",
            f"새 후보 {self.inserted}곳 / 기존 맛집과 연결 {self.linked}곳 / 갱신 {self.refreshed}곳",
            f"건너뜀: {skipped}",
            *([f"  분류 밖: " + ", ".join(f"{k} {v}" for k, v in self.unmapped.most_common())] if self.unmapped else []),
            f"이번 검색에 없던 활성 맛집: {len(self.missing)}곳"
            + "".join(f"\n  - #{i} {n}" for i, n in self.missing),
        ]
        if self.truncated:
            lines.append(f"주의: 더 나눌 수 없는데 45개를 넘은 영역 {self.truncated}곳 (일부 누락 가능)")
        return "\n".join(lines)


def apply(conn: psycopg.Connection, result: CollectResult, rect: Rect = config.SEARCH_RECT) -> Report:
    rep = Report(fetched=len(result.documents), truncated=len(result.truncated))
    places: list[Place] = []
    for doc in result.documents:
        place, reason = to_place(doc)
        if reason:
            rep.skipped[reason] += 1
            if reason == "category_unmapped":
                rep.unmapped[second_category(doc.get("category_name", ""))] += 1
        else:
            places.append(place)

    # 1) 이미 카카오 id로 연결된 곳은 갱신
    fresh: list[Place] = []
    for p in places:
        row = conn.execute("SELECT id, status FROM restaurants WHERE kakao_place_id = %s", [p.kakao_id]).fetchone()
        if not row:
            fresh.append(p)
            continue
        rid, status = row
        if status == "suggested":
            # 아직 아무도 검토하지 않은 후보는 카카오 쪽 최신 값으로 통째로 갱신
            conn.execute(
                """UPDATE restaurants SET name = %s, category = %s, area = %s, source_url = %s,
                     address = %s, lng = %s, lat = %s, last_seen_at = now() WHERE id = %s""",
                [p.name, p.category, p.area, p.url, p.address, p.lng, p.lat, rid])
        else:
            # 검토를 거친 곳: 이름·분류·지역·출처 링크는 사람이 정한 값이므로 위치 정보만 갱신
            conn.execute(
                "UPDATE restaurants SET address = %s, lng = %s, lat = %s, last_seen_at = now() WHERE id = %s",
                [p.address, p.lng, p.lat, rid])
        rep.refreshed += 1

    # 2) 카카오 id가 없는 기존 맛집과 이름으로 연결. 먼저 정규화 이름이 정확히 같은 곳,
    #    다음으로 지점명('경성대', '부산점' 등)을 뗀 이름이 같은 곳. 지점명을 뗀 비교는 기존 맛집 쪽에서도,
    #    이번에 받은 장소 쪽에서도 그 이름이 딱 하나일 때만 쓴다 (같은 체인 두 지점을 잘못 잇지 않게).
    unlinked = dict(conn.execute("SELECT id, name FROM restaurants WHERE kakao_place_id IS NULL").fetchall())

    def link(p: Place, rid: int) -> None:
        conn.execute(
            """UPDATE restaurants SET kakao_place_id = %s, address = %s, lng = %s, lat = %s,
                 last_seen_at = now() WHERE id = %s""",
            [p.kakao_id, p.address, p.lng, p.lat, rid])
        del unlinked[rid]
        rep.linked += 1

    rest: list[Place] = []
    for p in fresh:
        same = [rid for rid, name in unlinked.items() if norm_name(name) == norm_name(p.name)]
        if len(same) == 1:
            link(p, same[0])
        elif len(same) > 1:
            rep.skipped["ambiguous_name"] += 1
        else:
            rest.append(p)

    place_cores = Counter(core_name(p.name) for p in places)
    new: list[Place] = []
    for p in rest:
        core = core_name(p.name)
        same = [rid for rid, name in unlinked.items() if core_name(name) == core]
        if len(same) == 1 and place_cores[core] == 1:
            link(p, same[0])
        else:
            new.append(p)

    # 3) 나머지는 검토 대기 후보로
    for p in new:
        cur = conn.execute(
            """INSERT INTO restaurants (source_key, name, area, category, source_url, status, collected_at,
                                        kakao_place_id, address, lng, lat, last_seen_at)
               VALUES (%s, %s, %s, %s, %s, 'suggested', now(), %s, %s, %s, %s, now())
               ON CONFLICT (name, area) DO NOTHING""",
            [f"kakao:{p.kakao_id}", p.name, p.area, p.category, p.url, p.kakao_id, p.address, p.lng, p.lat])
        if cur.rowcount:
            rep.inserted += 1
        else:
            rep.skipped["name_area_conflict"] += 1  # 같은 지역에 같은 이름의 다른 장소가 이미 있음

    x1, y1, x2, y2 = rect
    rep.missing = conn.execute(
        """SELECT id, name FROM restaurants
           WHERE status = 'active' AND kakao_place_id IS NOT NULL
             AND lng BETWEEN %s AND %s AND lat BETWEEN %s AND %s
             AND last_seen_at < now()
           ORDER BY id""",
        [x1, x2, y1, y2]).fetchall()
    return rep


def run_collection(conn: psycopg.Connection, client: KakaoClient, rect: Rect = config.SEARCH_RECT,
                   *, dry_run: bool = False) -> Report:
    """수집 -> 반영 -> 실행 기록. 실패하면 맛집 변경은 롤백하고 실패 기록만 남긴 뒤 예외를 다시 던진다."""
    started = conn.execute("SELECT now()").fetchone()[0]
    conn.rollback()  # started만 읽고 트랜잭션은 새로 시작
    try:
        result = collect(client, rect)
        rep = apply(conn, result, rect)
        rep.requests = client.requests
    except Exception as e:
        conn.rollback()
        if not dry_run:
            conn.execute(
                """INSERT INTO collection_runs (started_at, finished_at, status, requests, error)
                   VALUES (%s, now(), 'failed', %s, %s)""",
                [started, client.requests, f"{type(e).__name__}: {e}"[:500]])
            conn.commit()
        raise
    if dry_run:
        conn.rollback()
        return rep
    conn.execute(
        """INSERT INTO collection_runs (started_at, finished_at, status, requests, fetched, inserted,
                                        linked, refreshed, skipped, missing)
           VALUES (%s, now(), 'succeeded', %s, %s, %s, %s, %s, %s, %s)""",
        [started, rep.requests, rep.fetched, rep.inserted, rep.linked, rep.refreshed,
         json.dumps({**rep.skipped, **({"unmapped_by_category": dict(rep.unmapped)} if rep.unmapped else {})},
                    ensure_ascii=False), len(rep.missing)])
    conn.commit()
    return rep
