"""5단계: 맛집 수집 파이프라인.

실제 카카오 API는 부르지 않는다. 문서에 적힌 규칙(rect 필터, 한 번에 최대 45개, 페이지당 15개,
is_end)대로 동작하는 가짜 서버를 httpx.MockTransport로 만들어 쓴다.
가짜 서버의 장소 목록은 테스트용으로 만든 것이다 (실제 응답을 녹화한 것이 아님).
"""
import random
from urllib.parse import parse_qs

import httpx
import psycopg
import pytest

from pipeline import config, review, store
from pipeline.__main__ import main
from pipeline.kakao import KakaoAuthError, KakaoClient, KakaoError, collect
from pipeline.normalize import core_name, guess_area, map_category, norm_name, to_place

KEY = "test-key-not-real"
X1, Y1, X2, Y2 = config.SEARCH_RECT


def doc(i, name=None, category="음식점 > 한식 > 국밥", x=None, y=None):
    rnd = random.Random(i)
    return {
        "id": str(9000000 + i),
        "place_name": name or f"테스트식당{i}",
        "category_name": category,
        "category_group_code": "FD6",
        "address_name": "부산 남구 대연동",
        "road_address_name": f"부산 남구 수영로 {i}",
        "x": str(x if x is not None else rnd.uniform(X1, X2)),
        "y": str(y if y is not None else rnd.uniform(Y1, Y2)),
        "place_url": f"http://place.map.kakao.com/{9000000 + i}",
    }


class FakeKakao:
    """카카오 '카테고리로 장소 검색'을 흉내 낸다."""

    def __init__(self, places, fail_after=None, status=200):
        self.places, self.fail_after, self.status = places, fail_after, status
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"KakaoAK {KEY}"
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        self.calls.append(q)
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            return httpx.Response(self.status, text="server error")
        assert q["category_group_code"] == "FD6"
        page, size = int(q["page"]), int(q["size"])
        assert 1 <= page <= 45 and 1 <= size <= 15
        x1, y1, x2, y2 = map(float, q["rect"].split(","))
        inside = [p for p in self.places if x1 <= float(p["x"]) <= x2 and y1 <= float(p["y"]) <= y2]
        pageable = min(len(inside), 45)
        docs = inside[:pageable][(page - 1) * size: page * size]
        return httpx.Response(200, json={
            "meta": {"total_count": len(inside), "pageable_count": pageable,
                     "is_end": page * size >= pageable, "same_name": None},
            "documents": docs})


def client_for(fake, **kw):
    return KakaoClient(KEY, transport=httpx.MockTransport(fake), sleep=lambda s: None, **kw)


@pytest.fixture
def clean(db_url):
    """수집이 만든 행을 테스트 전후로 지워서, 다른 테스트가 보는 시드 맛집 43곳을 그대로 둔다."""
    def wipe():
        with psycopg.connect(db_url) as c:
            c.execute("DELETE FROM restaurants WHERE source_key LIKE 'kakao:%'")
            c.execute("""UPDATE restaurants SET kakao_place_id = NULL, address = NULL, lng = NULL, lat = NULL,
                           last_seen_at = NULL""")
            c.execute("DELETE FROM collection_runs")
    wipe()
    yield
    wipe()


# --- 정규화 ----------------------------------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("음식점 > 한식 > 국밥", ("한식", None)),
    ("음식점 > 한식 > 육류,고기 > 삼겹살", ("고기", None)),
    ("음식점 > 일식 > 초밥,롤", ("일식", None)),
    ("음식점 > 분식", ("분식", None)),
    ("음식점 > 술집 > 호프,요리주점", (None, "bar")),
    ("음식점 > 아시아음식 > 베트남음식", (None, "category_unmapped")),
    ("음식점 > 카페", (None, "category_unmapped")),
    ("가정,생활 > 문구", (None, "not_restaurant")),
])
def test_map_category(name, expected):
    assert map_category(name) == expected


def test_norm_name_ignores_spaces_case_and_symbols():
    assert norm_name("영진돼지국밥 경성부경점") == norm_name("영진돼지국밥경성부경점")
    assert norm_name("On the Yard 경성대") == norm_name("on the yard 경성대")
    assert norm_name("창춘마라면관&마라탕") == "창춘마라면관마라탕"


@pytest.mark.parametrize("a,b", [
    ("겐로쿠우동 경성대", "겐로쿠우동 부산점"),
    ("1953형제돼지국밥 본점", "1953 형제돼지국밥"),
    ("텐달러 스테이크 앤 파스타 대연본점", "텐달러스테이크앤파스타"),
    ("정우식당 경성대부경대", "정우식당"),
])
def test_core_name_strips_branch_words(a, b):
    assert core_name(a) == core_name(b)


def test_core_name_keeps_first_word_and_real_differences():
    assert core_name("부산점") == "부산점"                       # 첫 단어는 떼지 않는다
    assert core_name("코이요스시 경성대") != core_name("코이요 부산본점")
    assert core_name("알천 대연동") != core_name("알천순대곱창전골전문점 알천본점")


def test_to_place_and_area_guess():
    x, y = config.AREAS["경성대 주변"]
    p, reason = to_place(doc(1, x=x, y=y + 0.0001))
    assert reason is None and p.area == "경성대 주변" and p.address == "부산 남구 수영로 1"
    assert to_place({**doc(2), "x": "?"}) == (None, "bad_coordinates")
    assert guess_area(*config.AREAS["경성대·부경대역"]) == "경성대·부경대역"


# --- 영역 분할 수집 ----------------------------------------------------------------------

def test_collect_splits_until_every_place_is_reachable():
    """한 번에 45개만 주는 API에서 200곳 + 분할 경계선 위 장소까지 빠짐없이, 한 번씩만 받는다."""
    mx, my = (X1 + X2) / 2, (Y1 + Y2) / 2
    places = [doc(i) for i in range(200)] + [doc(500, x=mx, y=my), doc(501, x=mx, y=Y1)]
    fake = FakeKakao(places)
    result = collect(client_for(fake))
    ids = [d["id"] for d in result.documents]
    assert sorted(ids) == sorted(p["id"] for p in places) and len(ids) == len(set(ids))
    assert result.truncated == []
    assert all(int(c["page"]) <= 3 for c in fake.calls)


def test_collect_reports_area_it_cannot_split_further():
    """같은 건물에 60곳이 있으면 아무리 나눠도 45개를 넘는다 -> 받은 만큼 받고 '누락 가능'으로 보고."""
    fake = FakeKakao([doc(i, x=129.1, y=35.135) for i in range(60)])
    result = collect(client_for(fake), max_depth=2)
    assert len(result.documents) == 45 and len(result.truncated) == 1


# --- 클라이언트 --------------------------------------------------------------------------

def test_client_retries_rate_limit_then_succeeds():
    responses = iter([httpx.Response(429), httpx.Response(503),
                      httpx.Response(200, json={"meta": {}, "documents": []})])
    waits = []
    c = KakaoClient(KEY, transport=httpx.MockTransport(lambda r: next(responses)), sleep=waits.append)
    assert c.search_page(config.SEARCH_RECT, 1) == {"meta": {}, "documents": []}
    assert c.requests == 3 and waits == [1.0, 2.0]


def test_client_gives_up_after_retries():
    c = client_for(FakeKakao([], fail_after=0, status=500), retries=2)
    with pytest.raises(KakaoError, match="500"):
        c.search_page(config.SEARCH_RECT, 1)
    assert c.requests == 3


def test_client_does_not_retry_auth_errors():
    c = client_for(lambda r: httpx.Response(401, json={"errorType": "AccessDeniedError"}))
    with pytest.raises(KakaoAuthError):
        c.search_page(config.SEARCH_RECT, 1)
    assert c.requests == 1
    with pytest.raises(KakaoAuthError):
        KakaoClient("")


# --- DB 반영 ---------------------------------------------------------------------------

SEED_NAME = "거창맷돌순두부"  # 시드에 있는 맛집 (가격 10000원, 사람이 확인)


def places_fixture():
    return [doc(1, name=SEED_NAME), doc(2, name="새로생긴 국밥"), doc(3, name="알천순대곱창전골전문점 알천본점"),
            doc(4, name="동네호프", category="음식점 > 술집 > 호프,요리주점"),
            doc(5, name="쌀국수집", category="음식점 > 아시아음식 > 베트남음식"),
            doc(6, name="고기굽는집", category="음식점 > 한식 > 육류,고기 > 삼겹살")]


def restaurant(conn, **where):
    conn.rollback()
    k, v = next(iter(where.items()))
    return conn.execute(
        f"""SELECT id, name, status, category, price_krw, price_verified, source_url, kakao_place_id,
                   last_seen_at FROM restaurants WHERE {k} = %s""", [v]).fetchone()


def test_first_run_links_seed_and_adds_candidates(clean, conn, client):
    before = restaurant(conn, name=SEED_NAME)
    rep = store.run_collection(conn, client_for(FakeKakao(places_fixture())))
    assert (rep.fetched, rep.inserted, rep.linked, rep.refreshed) == (6, 3, 1, 0)
    assert rep.skipped == {"bar": 1, "category_unmapped": 1}

    after = restaurant(conn, name=SEED_NAME)
    # 연결만 되고, 사람이 확인한 가격·출처 링크는 그대로
    assert after[7] == "9000001" and after[4:7] == before[4:7] and after[2] == "active"
    assert restaurant(conn, name="고기굽는집")[2:4] == ("suggested", "고기")
    # 검토 전 후보는 앱에 보이지 않는다
    names = [r["name"] for r in client.get("/api/restaurants").json()]
    assert len(names) == 43 and "새로생긴 국밥" not in names

    assert rep.unmapped == {"아시아음식": 1}
    run = conn.execute("SELECT status, inserted, linked, skipped FROM collection_runs").fetchall()
    assert run == [("succeeded", 3, 1, {"bar": 1, "category_unmapped": 1,
                                         "unmapped_by_category": {"아시아음식": 1}})]


def test_second_run_is_idempotent(clean, conn):
    fake = FakeKakao(places_fixture())
    store.run_collection(conn, client_for(fake))
    count = conn.execute("SELECT count(*) FROM restaurants").fetchone()[0]
    rep = store.run_collection(conn, client_for(fake))
    assert (rep.inserted, rep.linked, rep.refreshed) == (0, 0, 4)
    assert conn.execute("SELECT count(*) FROM restaurants").fetchone()[0] == count


def test_rejected_candidate_does_not_come_back(clean, conn):
    fake = FakeKakao(places_fixture())
    store.run_collection(conn, client_for(fake))
    rid = restaurant(conn, name="새로생긴 국밥")[0]
    review.apply_rows(conn, [{"id": str(rid), "action": "reject"}])
    conn.commit()
    rep = store.run_collection(conn, client_for(fake))
    assert rep.inserted == 0 and restaurant(conn, id=rid)[2] == "rejected"


def test_active_place_missing_from_search_is_reported_not_closed(clean, conn):
    store.run_collection(conn, client_for(FakeKakao(places_fixture())))
    rep = store.run_collection(conn, client_for(FakeKakao(places_fixture()[1:])))  # 순두부집이 빠짐
    seed = restaurant(conn, name=SEED_NAME)
    assert rep.missing == [(seed[0], SEED_NAME)] and seed[2] == "active"


def test_failed_run_changes_nothing_but_is_recorded(clean, conn):
    """200곳이라 여러 번 호출하는 중간에 서버가 계속 500 -> 맛집은 그대로, 실패 기록은 남는다."""
    places = places_fixture() + [doc(i) for i in range(100, 300)]
    count = conn.execute("SELECT count(*) FROM restaurants").fetchone()[0]
    conn.rollback()
    with pytest.raises(KakaoError):
        store.run_collection(conn, client_for(FakeKakao(places, fail_after=5, status=500), retries=1))
    assert conn.execute("SELECT count(*) FROM restaurants").fetchone()[0] == count
    assert restaurant(conn, name=SEED_NAME)[7] is None
    (status, requests, error), = conn.execute("SELECT status, requests, error FROM collection_runs").fetchall()
    assert status == "failed" and requests == 7 and "500" in error and KEY not in error


def test_dry_run_leaves_no_trace(clean, conn):
    rep = store.run_collection(conn, client_for(FakeKakao(places_fixture())), dry_run=True)
    assert rep.inserted == 3
    assert conn.execute("SELECT count(*) FROM restaurants WHERE source_key LIKE 'kakao:%'").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM collection_runs").fetchone()[0] == 0


# --- 사람 검토 ---------------------------------------------------------------------------

@pytest.fixture
def candidates(clean, conn):
    store.run_collection(conn, client_for(FakeKakao(places_fixture())))
    rows = {r["name"]: r for r in review.export_rows(conn)}
    conn.rollback()
    return rows


def test_export_lists_candidates_with_duplicate_hint(candidates, conn):
    assert set(candidates) == {"새로생긴 국밥", "알천순대곱창전골전문점 알천본점", "고기굽는집"}
    seed = conn.execute("SELECT id FROM restaurants WHERE name = '알천 대연동'").fetchone()[0]
    assert candidates["알천순대곱창전골전문점 알천본점"]["possible_duplicate"] == f"{seed}:알천 대연동"
    assert candidates["새로생긴 국밥"]["possible_duplicate"] == ""


def test_approve_with_price_shows_in_app_and_budget_filter(candidates, conn, client):
    row = {**candidates["새로생긴 국밥"], "action": "approve", "menu": "돼지국밥",
           "price_krw": "9,000", "price_per_person": "Y"}
    assert review.apply_rows(conn, [row]) == {"approve": 1, "reject": 0, "merge": 0}
    conn.commit()
    cheap = client.get("/api/restaurants", params={"max_price": 9000}).json()
    hit = [r for r in cheap if r["name"] == "새로생긴 국밥"]
    assert hit and hit[0]["price_verified"] and hit[0]["menu"] == "돼지국밥"


def test_approve_without_price_is_shown_but_not_in_budget_filter(candidates, conn, client):
    review.apply_rows(conn, [{**candidates["고기굽는집"], "action": "approve"}])
    conn.commit()
    assert "고기굽는집" in [r["name"] for r in client.get("/api/restaurants").json()]
    assert "고기굽는집" not in [r["name"] for r in client.get("/api/restaurants", params={"max_price": 50000}).json()]


def test_merge_moves_kakao_link_to_existing_restaurant(candidates, conn):
    seed_id = conn.execute("SELECT id FROM restaurants WHERE name = '알천 대연동'").fetchone()[0]
    cand = candidates["알천순대곱창전골전문점 알천본점"]
    review.apply_rows(conn, [{**cand, "action": f"merge:{seed_id}"}])
    conn.commit()
    assert restaurant(conn, id=cand["id"]) is None
    merged = restaurant(conn, id=seed_id)
    assert merged[7] == "9000003" and merged[2] == "active"


def test_invalid_review_applies_nothing(candidates, conn):
    rows = [{**candidates["새로생긴 국밥"], "action": "approve", "price_krw": "9000"},  # 올바름
            {**candidates["고기굽는집"], "action": "approve", "category": "디저트", "price_krw": "-1"},
            {**candidates["알천순대곱창전골전문점 알천본점"], "action": "delete"},
            {"id": "999999", "action": "reject"}]
    with pytest.raises(review.ReviewError) as e:
        review.apply_rows(conn, rows)
    assert len(e.value.errors) == 4
    conn.rollback()
    assert restaurant(conn, name="새로생긴 국밥")[2] == "suggested"


def test_per_person_needs_price(candidates, conn):
    with pytest.raises(review.ReviewError, match="price_krw가 필요"):
        review.apply_rows(conn, [{**candidates["고기굽는집"], "action": "approve", "price_per_person": "Y"}])


# --- 명령줄 ------------------------------------------------------------------------------

def test_cli_review_roundtrip_through_excel_style_csv(candidates, db_url, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", db_url)
    path = tmp_path / "review.csv"
    assert main(["review", "export", str(path)]) == 0
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")  # 엑셀이 한글을 제대로 읽도록 BOM
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    lines = [l.replace(",,새로생긴 국밥,", ",reject,새로생긴 국밥,", 1) for l in lines]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    assert main(["review", "apply", str(path)]) == 0
    assert "제외 1곳" in capsys.readouterr().out

    path.write_bytes("id,action\n1,approve\n".encode("cp949"))
    assert main(["review", "apply", str(path)]) == 1  # 1번은 이미 활성 맛집이라 거부
    path.write_bytes("id,action,name\n1,approve,알천 대연동\n".encode("cp949"))
    assert main(["review", "apply", str(path)]) == 1
    assert "UTF-8" in capsys.readouterr().err


def test_cli_collect_without_key(monkeypatch, db_url, capsys):
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.delenv("KAKAO_REST_API_KEY", raising=False)
    assert main(["collect"]) == 2
    assert "KAKAO_REST_API_KEY" in capsys.readouterr().err


def test_ambiguous_name_is_not_linked(clean, conn):
    """카카오 id가 없는 같은 이름의 맛집이 두 곳이면 어느 쪽인지 모르므로 연결하지 않는다."""
    for area in config.AREAS:  # 정리(clean)가 지우도록 source_key를 kakao:로 시작하게 둔다
        conn.execute("""INSERT INTO restaurants (source_key, name, area, category, status)
                        VALUES (%s, '중복식당', %s, '한식', 'active')""", [f"kakao:test-{area}", area])
    conn.commit()
    rep = store.run_collection(conn, client_for(FakeKakao([doc(1, name="중복 식당")])))
    assert rep.linked == 0 and rep.inserted == 0 and rep.skipped == {"ambiguous_name": 1}
    assert conn.execute("SELECT count(*) FROM restaurants WHERE kakao_place_id IS NOT NULL").fetchone()[0] == 0


def test_branch_name_links_only_when_unique_on_both_sides(clean, conn):
    """'겐로쿠우동 경성대'(시드)와 카카오 '겐로쿠우동 부산점'은 지점명을 떼면 같아 연결된다.
    같은 체인 두 지점이 함께 잡히면 어느 쪽인지 모르므로 연결하지 않는다."""
    seed = "겐로쿠우동 경성대"
    rep = store.run_collection(conn, client_for(FakeKakao([doc(1, name="겐로쿠우동 부산점")])))
    assert rep.linked == 1 and restaurant(conn, name=seed)[7] == "9000001"

    conn.execute("UPDATE restaurants SET kakao_place_id = NULL WHERE name = %s", [seed])
    conn.execute("DELETE FROM restaurants WHERE source_key LIKE 'kakao:%'")
    conn.commit()
    rep = store.run_collection(conn, client_for(FakeKakao(
        [doc(11, name="겐로쿠우동 부산점"), doc(12, name="겐로쿠우동 대연점")])))
    assert rep.linked == 0 and rep.inserted == 2 and restaurant(conn, name=seed)[7] is None


def test_exact_name_wins_over_branch_name(clean, conn):
    """정확히 같은 이름이 있으면 그쪽에 연결하고, 지점명만 같은 다른 장소는 새 후보가 된다."""
    seed = "영진돼지국밥 경성부경점"
    rep = store.run_collection(conn, client_for(FakeKakao(
        [doc(21, name="영진돼지국밥 대연점"), doc(22, name=seed)])))
    assert restaurant(conn, name=seed)[7] == "9000022" and rep.linked == 1 and rep.inserted == 1
