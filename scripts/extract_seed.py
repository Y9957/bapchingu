"""index.html 안에 하드코딩된 데모 데이터를 CSV로 추출한다.

사용법:
    python scripts/extract_seed.py seed/source/prototype_v4.4.html

    2단계부터 frontend/index.html은 API에서 데이터를 받으므로 데모 배열이 없다.
    원본 프로토타입(v4.4)은 seed/source/에 보관하고, 시드는 그 파일에서 뽑는다.

결과:
    seed/posts.csv        모집글 (initial().posts + extendedDemoPosts)
    seed/restaurants.csv  맛집 (demoRestaurants)

왜 CSV인가:
    HTML 안의 자바스크립트 배열은 사람이 검토하기 어렵다. CSV로 한 번 빼 두면
    스프레드시트로 열어 품질을 확인할 수 있고, 적재 스크립트(load_seed.py)는
    HTML 구조가 바뀌어도 CSV만 보면 된다. 추출과 적재를 분리한 것이 핵심이다.
"""
import csv
import json
import sys
from pathlib import Path

import json5  # 따옴표 없는 키, 작은따옴표 문자열 같은 JS 객체 문법을 읽기 위함

ROOT = Path(__file__).resolve().parent.parent


def slice_array(src: str, start: int) -> str:
    """start 위치의 '['부터 짝이 맞는 ']'까지 잘라낸다. 문자열 안의 괄호는 무시한다."""
    assert src[start] == "["
    depth, quote, escaped = 0, None, False
    for i in range(start, len(src)):
        ch = src[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise ValueError("배열의 끝을 찾지 못했습니다")


def find_array(script: str, marker: str) -> list:
    pos = script.find(marker)
    if pos < 0:
        raise ValueError(f"'{marker}'를 찾지 못했습니다")
    bracket = script.find("[", pos)
    return json5.loads(slice_array(script, bracket))


def main(html_path: str) -> None:
    html = Path(html_path).read_text(encoding="utf-8")
    script = html[html.find("<script>") :]

    initial_posts = find_array(script[script.find("const initial=") :], "posts:")
    extended_posts = find_array(script, "const extendedDemoPosts")
    restaurants = find_array(script, "const demoRestaurants")

    # 같은 id가 두 배열에 있으면 앱과 똑같이 먼저 나온 것을 쓴다
    posts, seen = [], set()
    for p in initial_posts + extended_posts:
        if p["id"] not in seen:
            seen.add(p["id"])
            posts.append(p)

    out = ROOT / "seed"
    out.mkdir(exist_ok=True)

    post_cols = ["id", "who", "emoji", "dept", "title", "date", "time", "place",
                 "kind", "max", "joined", "topics", "desc", "demoRiceBase"]
    with open(out / "posts.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=post_cols, extrasaction="ignore")
        w.writeheader()
        for p in posts:
            row = dict(p)
            row["topics"] = json.dumps(p.get("topics", []), ensure_ascii=False)
            w.writerow(row)

    # budgetEligible: 가격이 1인 한 끼 기준인지 (100g·2인 세트 같은 가격은 False).
    # 앱의 예산 필터가 이 값을 쓰므로 DB까지 가져간다.
    rest_cols = ["id", "name", "area", "food", "menu", "price", "priceVerified", "budgetEligible",
                 "source", "votes"]
    with open(out / "restaurants.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=rest_cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(restaurants)

    priced = sum(1 for r in restaurants if r.get("price") is not None)
    print(f"모집글 {len(posts)}개 -> seed/posts.csv")
    print(f"맛집 {len(restaurants)}곳 (가격 확인 {priced}곳, 미확인 {len(restaurants) - priced}곳) -> seed/restaurants.csv")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("사용법: python scripts/extract_seed.py seed/source/prototype_v4.4.html")
    main(sys.argv[1])
