"""사람이 하는 검토 단계. 카카오에는 '1인 한 끼 가격'이 없으므로 가격은 사람이 확인해서 넣는다.

export: 검토 대기(suggested) 후보를 CSV로 뽑는다. 엑셀에서 열리도록 UTF-8 BOM으로 쓴다.
        추천한 사람이 많은 곳부터 나온다 (supporters).
apply : action 칸을 채운 CSV를 반영한다. 한 줄이라도 틀리면 아무것도 반영하지 않는다.
price-export / price-apply: 이미 있는 맛집의 가격 제보를 같은 방식으로 검토한다 (아래 PRICE_COLUMNS).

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
           "source", "supporters", "reports", "address", "place_url", "possible_duplicate"]
# supporters: 이 식당을 추천한 사람 수. reports: 추천한 사람들이 적은 메뉴·가격·이유 (참고용, apply에서 읽지 않음).
# 확인한 값만 menu·price_krw·price_per_person 칸에 옮겨 적는다. 그래야 '가격 확인됨'이 사람 확인을 뜻한다.

PRICE_COLUMNS = ["restaurant_id", "action", "name", "current_menu", "current_price_krw", "current_per_person",
                 "current_verified", "reporters", "reports", "menu", "price_krw", "price_per_person", "source_url"]
# action: accept(확인한 menu·price_krw·price_per_person으로 바꿈) / dismiss(제보를 반영하지 않음) / 빈칸(보류)
# menu를 비우면 지금 메뉴를 그대로 둔다. price_krw와 price_per_person(Y/N)은 꼭 적는다.


class ReviewError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("\n".join(errors))
        self.errors = errors


def _first_token(name: str) -> str:
    return norm_name(name.split()[0]) if name.split() else ""


def _report_text(menu, price, per_person, reason) -> str:
    parts = [menu or ""]
    if price:
        parts.append(f"{price:,}원" + {True: "(1인)", False: "(1인 아님)"}.get(per_person, ""))
    text = " ".join(p for p in parts if p)
    return f"{text} - {reason}" if reason and text else (reason or text)


def _reports(conn, rid: int, kind: str) -> list[str]:
    return [_report_text(*r) for r in conn.execute(
        """SELECT menu, price_krw, per_person, reason FROM restaurant_reports
           WHERE restaurant_id = %s AND kind = %s AND status = 'pending' ORDER BY id""", [rid, kind])]


def export_rows(conn: psycopg.Connection) -> list[dict]:
    others = conn.execute(
        "SELECT id, name FROM restaurants WHERE status IN ('active', 'closed') ORDER BY id").fetchall()
    rows = []
    for (rid, name, area, category, address, url, source_key, supporters) in conn.execute(
            """SELECT r.id, r.name, r.area, r.category, r.address, r.source_url, r.source_key,
                      (SELECT count(*) FROM restaurant_reports x
                        WHERE x.restaurant_id = r.id AND x.kind = 'suggest')::int AS supporters
               FROM restaurants r WHERE r.status = 'suggested'
               ORDER BY supporters DESC, r.id"""):  # 추천한 사람이 많은 곳부터
        key = _first_token(name)
        # 상호 첫 단어가 같으면 같은 가게일 수 있다 ('알천 대연동' vs '알천'). 판단은 사람이 한다.
        dup = []
        for oid, oname in others:
            other = _first_token(oname)
            if min(len(key), len(other)) >= 2 and (key.startswith(other) or other.startswith(key)):
                dup.append(f"{oid}:{oname}")
        rows.append({"id": rid, "action": "", "name": name, "area": area, "category": category,
                     "menu": "", "price_krw": "", "price_per_person": "",
                     "source": "사용자 추천" if (source_key or "").startswith("user:")
                               else "카카오 수집" + (" + 사용자 추천" if supporters else ""),
                     "supporters": supporters, "reports": " | ".join(_reports(conn, rid, "suggest")),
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
        # 추천 제보의 처리 결과도 남긴다 (승인·병합은 accepted, 제외는 dismissed)
        conn.execute(
            """UPDATE restaurant_reports SET status = %s, reviewed_at = now()
               WHERE restaurant_id = %s AND kind = 'suggest' AND status = 'pending'""",
            ["dismissed" if action == "reject" else "accepted", rid])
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
            # 추천 기록은 지우지 않고 대상 맛집으로 옮긴다 (후보 행을 지우면 같이 지워지므로 먼저)
            conn.execute("UPDATE restaurant_reports SET restaurant_id = %s WHERE restaurant_id = %s", [arg, rid])
            src = conn.execute(
                "DELETE FROM restaurants WHERE id = %s RETURNING kakao_place_id, address, lng, lat, last_seen_at",
                [rid]).fetchone()
            # 사용자 추천 후보는 카카오 정보가 없다. 없는 값으로 대상 맛집의 값을 지우지 않는다
            conn.execute(
                """UPDATE restaurants SET kakao_place_id = COALESCE(%s, kakao_place_id),
                     address = COALESCE(%s, address), lng = COALESCE(%s, lng), lat = COALESCE(%s, lat),
                     last_seen_at = COALESCE(%s, last_seen_at)
                   WHERE id = %s""", [*src, arg])
        counts[action] += 1
    return counts


# --- 가격 제보 검토 -----------------------------------------------------------------------

def price_export_rows(conn: psycopg.Connection) -> list[dict]:
    rows = []
    for (rid, name, menu, price, pp, verified, url, reporters) in conn.execute(
            """SELECT r.id, r.name, r.menu, r.price_krw, r.price_per_person, r.price_verified, r.source_url,
                      count(*)::int AS reporters
               FROM restaurant_reports rr JOIN restaurants r ON r.id = rr.restaurant_id
               WHERE rr.kind = 'price' AND rr.status = 'pending' AND r.status = 'active'
               GROUP BY r.id ORDER BY reporters DESC, r.id"""):
        rows.append({"restaurant_id": rid, "action": "", "name": name, "current_menu": menu or "",
                     "current_price_krw": price or "", "current_per_person": "Y" if pp else "N",
                     "current_verified": "Y" if verified else "N", "reporters": reporters,
                     "reports": " | ".join(_reports(conn, rid, "price")),
                     "menu": "", "price_krw": "", "price_per_person": "", "source_url": url or ""})
    return rows


def price_export_csv(conn: psycopg.Connection, path: Path) -> int:
    rows = price_export_rows(conn)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PRICE_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def price_apply_rows(conn: psycopg.Connection, rows: list[dict]) -> dict[str, int]:
    """가격 제보 반영. 검증을 먼저 전부 끝낸 뒤 반영한다. 커밋은 호출하는 쪽이 한다."""
    pending = {r[0] for r in conn.execute(
        """SELECT DISTINCT restaurant_id FROM restaurant_reports rr JOIN restaurants r ON r.id = rr.restaurant_id
           WHERE rr.kind = 'price' AND rr.status = 'pending' AND r.status = 'active'""")}
    errors, plan, seen = [], [], set()
    for n, row in enumerate(rows, start=2):
        action = (row.get("action") or "").strip()
        if not action:
            continue
        where = f"{n}행"
        try:
            rid = int(row.get("restaurant_id", ""))
        except ValueError:
            errors.append(f"{where}: restaurant_id가 숫자가 아닙니다")
            continue
        if rid not in pending:
            errors.append(f"{where}: #{rid}에는 검토 대기 중인 가격 제보가 없습니다")
            continue
        if rid in seen:
            errors.append(f"{where}: #{rid}가 두 번 나옵니다")
            continue
        seen.add(rid)
        if action == "dismiss":
            plan.append(("dismiss", rid, None))
        elif action == "accept":
            price_raw = (row.get("price_krw") or "").replace(",", "").strip()
            bad = []
            if not price_raw.isdigit() or int(price_raw) <= 0:
                bad.append("accept하려면 확인한 price_krw(0보다 큰 정수)가 필요합니다")
            try:
                per_person = _yes(row.get("price_per_person"))
            except ValueError:
                per_person = None
            if per_person is None:
                bad.append("price_per_person에 Y 또는 N을 적어야 합니다")
            if bad:
                errors += [f"{where}: {b}" for b in bad]
                continue
            plan.append(("accept", rid, ((row.get("menu") or "").strip() or None, int(price_raw), per_person)))
        else:
            errors.append(f"{where}: 알 수 없는 action '{action}' (accept, dismiss)")
    if errors:
        raise ReviewError(errors)

    counts = {"accept": 0, "dismiss": 0}
    for action, rid, arg in plan:
        if action == "accept":
            menu, price, per_person = arg
            conn.execute(
                """UPDATE restaurants SET menu = COALESCE(%s, menu), price_krw = %s, price_verified = true,
                     price_per_person = %s WHERE id = %s""", [menu, price, per_person, rid])
        conn.execute(
            """UPDATE restaurant_reports SET status = %s, reviewed_at = now()
               WHERE restaurant_id = %s AND kind = 'price' AND status = 'pending'""",
            ["accepted" if action == "accept" else "dismissed", rid])
        counts[action] += 1
    return counts
