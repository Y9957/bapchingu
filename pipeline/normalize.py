"""카카오 응답 한 건 -> 우리 맛집 행. DB를 모르는 순수 함수라 따로 테스트한다."""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

from . import config


@dataclass(frozen=True)
class Place:
    kakao_id: str
    name: str
    category: str
    area: str
    address: str | None
    lng: float
    lat: float
    url: str


def norm_name(name: str) -> str:
    """'영진돼지국밥 경성부경점' 과 '영진돼지국밥경성부경점' 을 같게 본다: 전각·대소문자·공백·기호 무시."""
    s = unicodedata.normalize("NFKC", name).lower()
    return re.sub(r"[^0-9a-z가-힣]", "", s)


# 시드와 카카오가 서로 다르게 붙이는 지점명. 이름 끝에 붙은 이런 단어는 떼고 비교한다.
BRANCH_WORDS = {"경성대", "부경대", "경성대부경대", "경성부경", "대연", "대연동", "부산", "남구", "본점"}


def core_name(name: str) -> str:
    """'겐로쿠우동 경성대' 와 '겐로쿠우동 부산점' -> 둘 다 '겐로쿠우동'. 첫 단어는 떼지 않는다."""
    tokens = name.split()
    while len(tokens) > 1 and (norm_name(tokens[-1]).endswith("점") or norm_name(tokens[-1]) in BRANCH_WORDS):
        tokens.pop()
    return norm_name(" ".join(tokens))


def second_category(category_name: str) -> str:
    parts = [p.strip() for p in category_name.split(">")]
    return parts[1] if len(parts) > 1 else "(없음)"


def map_category(category_name: str) -> tuple[str | None, str | None]:
    """(앱 분류, 건너뛴 이유) 중 하나만 채워서 돌려준다."""
    parts = [p.strip() for p in category_name.split(">")]
    if not parts or parts[0] != "음식점":
        return None, "not_restaurant"
    if len(parts) < 2:
        return None, "category_unmapped"
    second = parts[1]
    if second in config.EXCLUDED:
        return None, config.EXCLUDED[second]
    if second == "한식" and len(parts) > 2 and parts[2] == config.MEAT:
        return "고기", None
    if second in config.CATEGORY_MAP:
        return config.CATEGORY_MAP[second], None
    return None, "category_unmapped"


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    (lng1, lat1), (lng2, lat2) = a, b
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lng2 - lng1) * k, lat2 - lat1) * 111_320


def guess_area(lng: float, lat: float) -> str:
    return min(config.AREAS, key=lambda a: distance_m((lng, lat), config.AREAS[a]))


def to_place(doc: dict) -> tuple[Place | None, str | None]:
    category, reason = map_category(doc.get("category_name", ""))
    if reason:
        return None, reason
    try:
        lng, lat = float(doc["x"]), float(doc["y"])
    except (KeyError, ValueError):
        return None, "bad_coordinates"
    name = doc.get("place_name", "").strip()
    if not name or not doc.get("id"):
        return None, "missing_fields"
    return Place(
        kakao_id=str(doc["id"]),
        name=name,
        category=category,
        area=guess_area(lng, lat),
        address=(doc.get("road_address_name") or doc.get("address_name") or None),
        lng=lng,
        lat=lat,
        url=doc.get("place_url") or f"https://place.map.kakao.com/{doc['id']}",
    ), None
