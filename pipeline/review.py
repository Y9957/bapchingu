"""사람이 하는 검토 단계. 카카오에는 '1인 한 끼 가격'이 없으므로 가격은 사람이 확인해서 넣는다.

export: 검토 대기(suggested) 후보를 CSV로 뽑는다. 엑셀에서 열리도록 UTF-8 BOM으로 쓴다.
apply : action 칸을 채운 CSV를 반영한다. 한 줄이라도 틀리면 아무것도 반영하지 않는다.

action 값
  approve      앱에 보이게 한다 (active). price_krw를 넣으면 '가격 확인됨'이 된다.
  reject       후보에서 뺀다 (rejected). 다음 수집에서 다시 올라오지 않는다.
  merge:<id>   이미 있는 맛집 <id>와 같은 곳이다. 카카오 정보를 그 맛집에 붙이고 후보는 지운다.
  (빈칸)       아직 판단하지 않음. 그대로 둔다.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path

import psycopg

from . import config
from .normalize import norm_name

COLUMNS = ["id", "action", "name", "area", "category", "menu", "price_krw", "price_per_person",
           "source", "reported_menu", "reported_price_krw", "reported_per_person", "reason",
           "address", "place_url", "possible_duplicate"]
# reported_*와 reason은 사용자가 추천하며 적은 값이다 (참고용, apply에서 읽지 않음).
# 확인한 값만 menu·price_krw·price_per_person 칸에 옮겨 적는다. 그래야 '가격 확인됨'이 사람 확인을 뜻한다.


class ReviewError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("\n".join(errors))
        self.errors = errors


def _first_token(name: str) -> str:
    return norm_name(name.split()[0]) if name.split() else ""


def export_rows(conn: psycopg.Connection) -> list[dict]:
    others = conn.execute(
        "SELECT id, name FROM restaurants WHERE status IN ('active', 'closed') ORDER BY id").fetchall()
    rows = []
    for (rid, name, area, category, address, url, by_user, r_menu, r_price, r_pp, reason) in conn.execute(
            """SELECT id, name, area, category, address, source_url, suggested_by IS NOT NULL,
                      reported_menu, reported_price_krw, reported_per_person, suggest_reason
               FROM restaurants WHERE status = 'suggested'
               ORDER BY suggested_by IS NULL, id"""):  # 사용자 추천을 위에
        key = _first_token(name)
        # 상호 첫 단어가 같으면 같은 가게일 수 있다 ('알천 대연동' vs '알천'). 판단은 사람이 한다.
        dup = []
        for oid, oname in others:
            other = _first_token(oname)
            if min(len(key), len(other)) >= 2 and (key.startswith(other) or other.startswith(key)):
                dup.append(f"{oid}:{oname}")
        rows.append({"id": rid, "action": "", "name": name, "area": area, "category": category,
                     "menu": "", "price_krw": "", "price_per_person": "",
                     "source": "사용자 추천" if by_user else "카카오 수집",
                     "reported_menu": r_menu or "", "reported_price_krw": r_price or "",
                     "reported_per_person": {True: "Y", False: "N"}.get(r_pp, ""), "reason": reason or "",
                     "address": address or "",
                     "place_url": url or "", "possible_duplicate": " | ".join(dup)})
    return rows


def export_csv(conn: psycopg.Connection, path: Path) -> int:
    rows = export_rows(conn)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def read_csv(path: Path) -> list[dict]:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ReviewError(["CSV가 UTF-8이 아닙니다. 엑셀에서는 'CSV UTF-8(쉼표로 분리)'로 저장하세요"])
    return list(csv.DictReader(io.StringIO(text)))


def _yes(v: str) -> bool | None:
    v = (v or "").strip().lower()
    if v in ("", "n", "no", "false", "0", "아니오"):
        return False if v else None
    if v in ("y", "yes", "true", "1", "예"):
        return True
    raise ValueError(v)


def apply_rows(conn: psycopg.Connection, rows: list[dict]) -> dict[str, int]:
    """검증을 먼저 전부 끝낸 뒤 반영한다. 커밋은 호출하는 쪽이 한다."""
    errors, plan = [], []
    suggested = {rid: name for rid, name in conn.execute(
        "SELECT id, name FROM restaurants WHERE status = 'suggested'")}
    seen_ids = set()
    for n, row in enumerate(rows, start=2):  # 1행은 머리글
        action = (row.get("action") or "").strip()
        if not action:
            continue
        where = f"{n}행"
        try:
            rid = int(row.get("id", ""))
        except ValueError:
            errors.append(f"{where}: id가 숫자가 아닙니다")
            continue
        if rid not in suggested:
            errors.append(f"{where}: #{rid}는 검토 대기 후보가 아닙니다 (이미 처리했거나 없는 id)")
            continue
        if rid in seen_ids:
            errors.append(f"{where}: #{rid}가 두 번 나옵니다")
            continue
        seen_ids.add(rid)

        if action == "reject":
            plan.append(("reject", rid, None))
        elif action == "approve":
            name = (row.get("name") or "").strip()
            area = (row.get("area") or "").strip()
            category = (row.get("category") or "").strip()
            menu = (row.get("menu") or "").strip() or None
            price_raw = (row.get("price_krw") or "").replace(",", "").strip()
            bad = []
            if not name:
                bad.append("name이 비어 있습니다")
            if area not in config.AREAS:
                bad.append(f"area는 {list(config.AREAS)} 중 하나여야 합니다")
            if category not in config.APP_CATEGORIES:
                bad.append(f"category는 {config.APP_CATEGORIES} 중 하나여야 합니다")
            price = None
            if price_raw:
                if not price_raw.isdigit() or int(price_raw) <= 0:
                    bad.append("price_krw는 0보다 큰 정수여야 합니다")
                else:
                    price = int(price_raw)
            try:
                per_person = _yes(row.get("price_per_person"))
            except ValueError:
                bad.append("price_per_person은 Y 또는 N입니다")
                per_person = None
            if per_person and price is None:
                bad.append("price_per_person=Y면 price_krw가 필요합니다")
            if bad:
                errors += [f"{where}: {b}" for b in bad]
                continue
            plan.append(("approve", rid, (name, area, category, menu, price, bool(per_person))))
        elif action.startswith("merge:"):
            try:
                target = int(action.split(":", 1)[1])
            except ValueError:
                errors.append(f"{where}: merge:<맛집 id> 형식이어야 합니다")
                continue
            t = conn.execute("SELECT status, kakao_place_id FROM restaurants WHERE id = %s", [target]).fetchone()
            if t is None or t[0] in ("suggested", "rejected"):
                errors.append(f"{where}: merge 대상 #{target}는 검토를 거친 맛집이어야 합니다")
            elif t[1] is not None:
                errors.append(f"{where}: #{target}는 이미 다른 카카오 장소와 연결돼 있습니다")
            else:
                plan.append(("merge", rid, target))
        else:
            errors.append(f"{where}: 알 수 없는 action '{action}' (approve, reject, merge:<id>)")

    if errors:
        raise ReviewError(errors)

    counts = {"approve": 0, "reject": 0, "merge": 0}
    for action, rid, arg in plan:
        if action == "reject":
            conn.execute("UPDATE restaurants SET status = 'rejected' WHERE id = %s", [rid])
        elif action == "approve":
            name, area, category, menu, price, per_person = arg
            try:
                conn.execute(
                    """UPDATE restaurants SET status = 'active', name = %s, area = %s, category = %s,
                         menu = %s, price_krw = %s, price_verified = %s, price_per_person = %s
                       WHERE id = %s""",
                    [name, area, category, menu, price, price is not None, per_person, rid])
            except psycopg.errors.UniqueViolation:
                conn.rollback()
                raise ReviewError([f"#{rid}: 같은 지역에 '{name}' 맛집이 이미 있습니다. merge:<id>를 쓰세요"])
        else:
            src = conn.execute(
                "DELETE FROM restaurants WHERE id = %s RETURNING kakao_place_id, address, lng, lat, last_seen_at",
                [rid]).fetchone()
            conn.execute(
                """UPDATE restaurants SET kakao_place_id = %s, address = %s, lng = %s, lat = %s, last_seen_at = %s
                   WHERE id = %s""", [*src, arg])
        counts[action] += 1
    return counts
