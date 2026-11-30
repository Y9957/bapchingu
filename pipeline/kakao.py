"""카카오 로컬 API '카테고리로 장소 검색' 클라이언트와 영역 분할 수집.

API 한 번에 최대 45개(15개 x 3페이지)만 받을 수 있다. 그래서 결과가 45개를 넘는 영역은
4등분해서 다시 검색한다 (쿼드트리). 이렇게 해야 범위 안의 음식점을 빠짐없이 받고,
'이번 수집에 없던 곳'을 폐업 의심으로 볼 수 있다.

문서: https://developers.kakao.com/docs/latest/ko/local/dev-guide (카테고리로 장소 검색하기)
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx

from . import config

BASE_URL = "https://dapi.kakao.com"
PATH = "/v2/local/search/category.json"
RETRY_STATUS = {429, 500, 502, 503, 504}


class KakaoError(RuntimeError):
    pass


class KakaoAuthError(KakaoError):
    """키가 없거나 틀림, 또는 앱에 카카오맵(로컬) 사용 설정이 꺼져 있음."""


Rect = tuple[float, float, float, float]  # (경도 min, 위도 min, 경도 max, 위도 max)


class KakaoClient:
    def __init__(self, api_key: str, *, transport: httpx.BaseTransport | None = None,
                 retries: int = 3, backoff: float = 1.0, sleep=time.sleep, timeout: float = 10.0):
        if not api_key:
            raise KakaoAuthError("KAKAO_REST_API_KEY가 비어 있습니다")
        # 키는 헤더로만 보낸다. 오류 메시지에 URL이 찍혀도 키는 드러나지 않는다.
        self._http = httpx.Client(base_url=BASE_URL, transport=transport, timeout=timeout,
                                  headers={"Authorization": f"KakaoAK {api_key}"})
        self.retries, self.backoff, self.sleep = retries, backoff, sleep
        self.requests = 0

    def close(self) -> None:
        self._http.close()

    def search_page(self, rect: Rect, page: int) -> dict:
        params = {
            "category_group_code": config.CATEGORY_GROUP,
            "rect": ",".join(f"{v:.6f}" for v in rect),
            "page": page,
            "size": config.PAGE_SIZE,
        }
        for attempt in range(self.retries + 1):
            self.requests += 1
            try:
                r = self._http.get(PATH, params=params)
            except httpx.TransportError as e:
                if attempt == self.retries:
                    raise KakaoError(f"카카오 API 연결 실패: {type(e).__name__}") from e
            else:
                if r.status_code == 200:
                    try:
                        return r.json()
                    except ValueError as e:
                        raise KakaoError("카카오 API 응답이 JSON이 아닙니다") from e
                if r.status_code in (401, 403):
                    raise KakaoAuthError(f"카카오 API 인증 실패 ({r.status_code}). 키와 카카오맵 사용 설정을 확인하세요")
                if r.status_code not in RETRY_STATUS or attempt == self.retries:
                    raise KakaoError(f"카카오 API 오류 {r.status_code}: {r.text[:200]}")
            self.sleep(self.backoff * 2 ** attempt)
        raise AssertionError("unreachable")


@dataclass
class CollectResult:
    documents: list[dict] = field(default_factory=list)   # id 기준 중복 제거
    truncated: list[Rect] = field(default_factory=list)   # 최대 깊이에서도 45개를 넘은 영역 (일부 누락 가능)


def split(rect: Rect) -> list[Rect]:
    x1, y1, x2, y2 = rect
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    return [(x1, y1, mx, my), (mx, y1, x2, my), (x1, my, mx, y2), (mx, my, x2, y2)]


def collect(client: KakaoClient, rect: Rect = config.SEARCH_RECT,
            max_depth: int = config.MAX_SPLIT_DEPTH) -> CollectResult:
    result, seen = CollectResult(), set()

    def add(docs):
        for d in docs:
            if d["id"] not in seen:  # 경계선 위의 장소는 이웃 영역에서 두 번 나올 수 있다
                seen.add(d["id"])
                result.documents.append(d)

    def visit(r: Rect, depth: int):
        first = client.search_page(r, 1)
        total = first["meta"]["total_count"]
        if total > config.MAX_RESULTS_PER_QUERY and depth < max_depth:
            for sub in split(r):
                visit(sub, depth + 1)
            return
        if total > config.MAX_RESULTS_PER_QUERY:
            result.truncated.append(r)
        add(first["documents"])
        page, meta = 1, first["meta"]
        while not meta["is_end"] and page * config.PAGE_SIZE < config.MAX_RESULTS_PER_QUERY:
            page += 1
            body = client.search_page(r, page)
            add(body["documents"])
            meta = body["meta"]

    visit(rect, 0)
    return result
